#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 可视化中控台本地 Web 服务（纯 Python 标准库，零 pip 依赖）
默认仅监听本机 127.0.0.1:8200，保证本地配置与命令行执行安全。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import secrets
import sys
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402

UI_INDEX_PATH = hub.HUB_DIR / "ui" / "index.html"
_VALID_QUOTA_LEVELS = ("green", "yellow", "red")

_SESSION_COOKIE_NAME = "hub_session"
_SESSION_TTL_SECONDS = 7 * 24 * 3600
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_FAILURES = 10
_DEFAULT_MAX_BODY_BYTES = 1024 * 1024
_LOGIN_MAX_BODY_BYTES = 4096


class PayloadTooLargeError(ValueError):
    """请求体超过允许上限。"""


class AuthConfigError(ValueError):
    """鉴权环境变量配置非法。"""


def _parse_pbkdf2_hash(raw_hash: str) -> tuple[int, bytes, bytes]:
    parts = raw_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        raise AuthConfigError("HUB_AUTH_PASS_HASH 格式必须为 pbkdf2_sha256$<iterations>$<salt_hex>$<dk_hex>")
    try:
        iterations = int(parts[1])
    except ValueError as exc:
        raise AuthConfigError("HUB_AUTH_PASS_HASH 迭代次数必须为整数") from exc
    if iterations < 100000:
        raise AuthConfigError("HUB_AUTH_PASS_HASH 迭代次数不能低于 100000")
    salt_hex, dk_hex = parts[2].strip(), parts[3].strip()
    if not salt_hex or not dk_hex:
        raise AuthConfigError("HUB_AUTH_PASS_HASH 的 salt 与摘要不能为空")
    try:
        salt = bytes.fromhex(salt_hex)
        dk = bytes.fromhex(dk_hex)
    except ValueError as exc:
        raise AuthConfigError("HUB_AUTH_PASS_HASH 的 salt 或摘要不是合法十六进制") from exc
    if not salt or len(dk) != 32:
        raise AuthConfigError("HUB_AUTH_PASS_HASH 的 salt 不能为空且摘要必须为 32 字节")
    return iterations, salt, dk


def load_auth_config() -> dict[str, Any]:
    """Fail-closed 加载鉴权配置；仅当用户名与哈希均未设置时关闭鉴权。"""
    user = (os.environ.get("HUB_AUTH_USER") or "").strip()
    pass_hash = (os.environ.get("HUB_AUTH_PASS_HASH") or "").strip()
    if not user and not pass_hash:
        return {"enabled": False}
    if not user or not pass_hash:
        raise AuthConfigError("HUB_AUTH_USER 与 HUB_AUTH_PASS_HASH 必须同时设置或同时留空")
    iterations, salt, dk = _parse_pbkdf2_hash(pass_hash)
    return {
        "enabled": True,
        "user": user,
        "iterations": iterations,
        "salt": salt,
        "dk": dk,
        "trust_proxy": (os.environ.get("HUB_TRUST_PROXY") or "").strip() == "1",
        "cookie_secure": (os.environ.get("HUB_COOKIE_SECURE") or "").strip() == "1",
    }


_AUTH_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_LOGIN_FAILURES: dict[str, list[float]] = {}
_AUTH_CONFIG_CACHE: dict[str, Any] | None = None


def _get_auth_config() -> dict[str, Any]:
    global _AUTH_CONFIG_CACHE
    if _AUTH_CONFIG_CACHE is None:
        _AUTH_CONFIG_CACHE = load_auth_config()
    return _AUTH_CONFIG_CACHE


def _verify_password(password: str, cfg: dict[str, Any]) -> bool:
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        cfg["salt"],
        cfg["iterations"],
    )
    return hmac.compare_digest(derived, cfg["dk"])


def _cleanup_expired_sessions_locked(now: float) -> None:
    expired = [tok for tok, info in _SESSIONS.items() if float(info.get("exp") or 0) <= now]
    for tok in expired:
        _SESSIONS.pop(tok, None)


def _create_session(user: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _AUTH_LOCK:
        _cleanup_expired_sessions_locked(now)
        _SESSIONS[token] = {"user": user, "exp": now + _SESSION_TTL_SECONDS}
    return token


def _get_session_user(token: str) -> str | None:
    if not token:
        return None
    now = time.time()
    with _AUTH_LOCK:
        info = _SESSIONS.get(token)
        if not info:
            return None
        if float(info.get("exp") or 0) <= now:
            _SESSIONS.pop(token, None)
            return None
        return str(info.get("user") or "")


def _revoke_session(token: str) -> None:
    if not token:
        return
    with _AUTH_LOCK:
        _SESSIONS.pop(token, None)


def _try_acquire_login_slot(client_ip: str) -> bool:
    """原子检查并预占一次登录尝试，防止并发请求绕过限流。"""
    now = time.time()
    cutoff = now - _LOGIN_WINDOW_SECONDS
    with _AUTH_LOCK:
        if len(_LOGIN_FAILURES) > 256:
            for ip in list(_LOGIN_FAILURES.keys()):
                valid = [ts for ts in _LOGIN_FAILURES[ip] if ts > cutoff]
                if valid:
                    _LOGIN_FAILURES[ip] = valid
                else:
                    _LOGIN_FAILURES.pop(ip, None)
        recent = [ts for ts in _LOGIN_FAILURES.get(client_ip, []) if ts > cutoff]
        if len(recent) >= _LOGIN_MAX_FAILURES:
            _LOGIN_FAILURES[client_ip] = recent
            return False
        recent.append(now)
        _LOGIN_FAILURES[client_ip] = recent
        return True


def _clear_login_failures(client_ip: str) -> None:
    with _AUTH_LOCK:
        _LOGIN_FAILURES.pop(client_ip, None)


def _parse_origin_tuple(raw_url: str) -> tuple[str, str, int] | None:
    value = (raw_url or "").strip()
    if not value or value.lower() == "null":
        return None
    try:
        parsed = urllib.parse.urlparse(value)
    except Exception:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, parsed.hostname.lower(), effective_port


def _parse_host_header(host_header: str, scheme: str) -> tuple[str, int] | None:
    raw = (host_header or "").strip()
    if not raw:
        return None
    try:
        parsed = urllib.parse.urlparse(f"{scheme}://{raw}")
    except Exception:
        return None
    if not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return parsed.hostname.lower(), effective_port


def _render_login_html() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Agent Hub 登录</title>
  <style>
    :root {
      --bg: #f6f7f9;
      --card: #ffffff;
      --border: #d9dde3;
      --text: #181c23;
      --muted: #5d6675;
      --accent: #1d4ed8;
      --accent-hover: #1e40af;
      --danger: #b91c1c;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    }
    .card {
      width: 100%;
      max-width: 360px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 24px;
    }
    h1 { margin: 0 0 6px; font-size: 18px; font-weight: 600; }
    p.sub { margin: 0 0 18px; font-size: 13px; color: var(--muted); }
    label { display: block; margin-bottom: 6px; font-size: 13px; font-weight: 500; }
    input {
      width: 100%;
      height: 38px;
      padding: 0 11px;
      margin-bottom: 14px;
      border: 1px solid var(--border);
      border-radius: 6px;
      font-size: 14px;
      color: var(--text);
      background: #fff;
      outline: none;
    }
    input:focus { border-color: var(--accent); }
    button[type="submit"] {
      width: 100%;
      height: 38px;
      border: 0;
      border-radius: 6px;
      background: var(--accent);
      color: #fff;
      font-size: 14px;
      font-weight: 500;
      cursor: pointer;
    }
    button[type="submit"]:hover:not(:disabled) { background: var(--accent-hover); }
    button[type="submit"]:disabled { opacity: 0.65; cursor: not-allowed; }
    .password-wrap {
      position: relative;
      margin-bottom: 14px;
    }
    .password-wrap input {
      margin-bottom: 0;
      padding-right: 40px;
    }
    .toggle-pw {
      position: absolute;
      right: 8px;
      top: 50%;
      transform: translateY(-50%);
      width: 28px;
      height: 28px;
      padding: 0;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      border: 0;
      border-radius: 4px;
      background: transparent;
      color: var(--muted);
      cursor: pointer;
    }
    .toggle-pw:hover { color: var(--text); }
    .err {
      margin: 0 0 12px;
      font-size: 13px;
      color: var(--danger);
      min-height: 18px;
    }
  </style>
</head>
<body>
  <main class="card">
    <h1>Agent Hub 调度面板</h1>
    <p class="sub">请输入账号密码以继续访问</p>
    <form id="login-form">
      <label for="username">用户名</label>
      <input id="username" name="username" type="text" autocomplete="username" required autofocus />
      <label for="password">密码</label>
      <div class="password-wrap">
        <input id="password" name="password" type="password" autocomplete="current-password" required />
        <button id="toggle-pw" class="toggle-pw" type="button" aria-label="显示密码" aria-pressed="false" title="显示密码">
          <svg id="eye-open" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z" />
            <circle cx="12" cy="12" r="3" />
          </svg>
          <svg id="eye-closed" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:none">
            <path d="M17.94 17.94A10.94 10.94 0 0 1 12 19c-6.5 0-10-7-10-7a18.6 18.6 0 0 1 5.06-5.94" />
            <path d="M9.9 4.24A10.94 10.94 0 0 1 12 5c6.5 0 10 7 10 7a18.6 18.6 0 0 1-2.16 3.19" />
            <path d="M14.12 14.12a3 3 0 1 1-4.24-4.24" />
            <line x1="2" y1="2" x2="22" y2="22" />
          </svg>
        </button>
      </div>
      <div id="err" class="err" role="alert"></div>
      <button id="submit-btn" type="submit">登录</button>
    </form>
  </main>
  <script>
    const form = document.getElementById("login-form");
    const errEl = document.getElementById("err");
    const btn = document.getElementById("submit-btn");
    const pwInput = document.getElementById("password");
    const togglePwBtn = document.getElementById("toggle-pw");
    const eyeOpen = document.getElementById("eye-open");
    const eyeClosed = document.getElementById("eye-closed");
    togglePwBtn.addEventListener("click", () => {
      const show = pwInput.type === "password";
      pwInput.type = show ? "text" : "password";
      eyeOpen.style.display = show ? "none" : "";
      eyeClosed.style.display = show ? "" : "none";
      togglePwBtn.setAttribute("aria-pressed", show ? "true" : "false");
      togglePwBtn.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
      togglePwBtn.setAttribute("title", show ? "隐藏密码" : "显示密码");
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (btn.disabled) return;
      errEl.textContent = "";
      btn.disabled = true;
      btn.textContent = "登录中...";
      try {
        const res = await fetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: document.getElementById("username").value.trim(),
            password: document.getElementById("password").value,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          errEl.textContent = data.error || "登录失败，请检查账号或密码";
          return;
        }
        window.location.replace("/");
      } catch (_err) {
        errEl.textContent = "网络异常，请稍后重试";
      } finally {
        btn.disabled = false;
        btn.textContent = "登录";
      }
    });
  </script>
</body>
</html>"""


def _update_override_section_entry(
    section: str,
    key: str,
    value: Any = None,
    *,
    remove: bool = False,
) -> dict[str, Any]:
    """通过 hub.update_local_override 原子更新或删除 local.override.json 指定映射键。"""
    def _mutator(override: dict[str, Any]) -> None:
        raw_map = override.get(section)
        section_map = dict(raw_map) if isinstance(raw_map, dict) else {}
        if remove:
            section_map.pop(key, None)
        else:
            section_map[key] = value
        override[section] = section_map

    return hub.update_local_override(_mutator)


def _parse_cooldown_until(raw_val: Any) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        return 0.0
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
        return val if math.isfinite(val) and val > 0 else 0.0
    text = str(raw_val).strip()
    if not text:
        return 0.0
    try:
        val = float(text)
        return val if math.isfinite(val) and val > 0 else 0.0
    except ValueError:
        pass
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        parsed = dt.datetime.fromisoformat(iso_text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        ts = parsed.timestamp()
        return ts if math.isfinite(ts) and ts > 0 else 0.0
    except ValueError:
        return 0.0


def _count_today_dispatches(agent_ids: list[str]) -> dict[str, int]:
    raw = hub.count_today_dispatches(agent_ids=agent_ids)
    counts: dict[str, int] = {aid: 0 for aid in agent_ids}
    if isinstance(raw, dict):
        for aid in agent_ids:
            counts[aid] = int(raw.get(aid, 0) or 0)
    return counts


def _safe_nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        num = int(val)
        return num if num >= 0 else 0
    except (TypeError, ValueError):
        return 0


def _safe_nonneg_float(val: Any) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        num = float(val)
        return num if math.isfinite(num) and num >= 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _get_auto_degrade_info_safe(agent_id: str) -> dict[str, Any]:
    fn = getattr(hub, "get_auto_degrade_info", None)
    if callable(fn):
        try:
            info = fn(agent_id)
            if isinstance(info, dict):
                remaining_raw = info.get("remaining_pct")
                remaining_pct: float | None
                try:
                    if remaining_raw is None or isinstance(remaining_raw, bool):
                        remaining_pct = None
                    else:
                        remaining_pct = float(remaining_raw)
                        if not math.isfinite(remaining_pct):
                            remaining_pct = None
                except (TypeError, ValueError):
                    remaining_pct = None
                triggered = str(info.get("triggered_level") or "green").strip().lower()
                if triggered not in _VALID_QUOTA_LEVELS:
                    triggered = "green"
                mode = str(info.get("mode") or "").strip() or "token_threshold"
                return {
                    "over_threshold": bool(info.get("over_threshold", False)),
                    "threshold": _safe_nonneg_int(info.get("threshold")),
                    "tokens_5h": _safe_nonneg_int(info.get("tokens_5h")),
                    "remaining_pct": remaining_pct,
                    "mode": mode,
                    "triggered_level": triggered,
                }
        except Exception:
            pass
    return {
        "over_threshold": False,
        "threshold": 0,
        "tokens_5h": 0,
        "remaining_pct": None,
        "mode": "token_threshold",
        "triggered_level": "green",
    }


def _build_quota_guard_safe(quotas: Any) -> dict[str, Any]:
    """优先调用 usage_stats.build_quota_guard；失败时本地兜底。"""
    try:
        import usage_stats  # type: ignore

        build_fn = getattr(usage_stats, "build_quota_guard", None)
        if callable(build_fn):
            guard = build_fn(quotas, agent="antigravity")
            if isinstance(guard, dict):
                return {
                    "mode": str(guard.get("mode") or "official_5h_pct"),
                    "remaining_pct": guard.get("remaining_pct"),
                    "warn_threshold_pct": _safe_nonneg_int(guard.get("warn_threshold_pct") or 25) or 25,
                    "critical_threshold_pct": _safe_nonneg_int(guard.get("critical_threshold_pct") or 10) or 10,
                    "triggered_level": (
                        str(guard.get("triggered_level") or "green").strip().lower()
                        if str(guard.get("triggered_level") or "green").strip().lower() in _VALID_QUOTA_LEVELS
                        else "green"
                    ),
                }
    except Exception:
        pass

    remaining_pct = None
    if isinstance(quotas, dict):
        snap = quotas.get("antigravity")
        if isinstance(snap, dict) and snap.get("available"):
            pools = snap.get("pools")
            values: list[float] = []
            if isinstance(pools, list):
                for pool in pools:
                    if not isinstance(pool, dict):
                        continue
                    raw = pool.get("remaining_5h")
                    try:
                        if raw is None or isinstance(raw, bool):
                            continue
                        num = float(raw)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(num) and 0 <= num <= 100:
                        values.append(num)
            if values:
                remaining_pct = round(min(values), 1)
    triggered = "green"
    if remaining_pct is not None:
        if remaining_pct <= 10:
            triggered = "red"
        elif remaining_pct <= 25:
            triggered = "yellow"
    return {
        "mode": "official_5h_pct",
        "remaining_pct": remaining_pct,
        "warn_threshold_pct": 25,
        "critical_threshold_pct": 10,
        "triggered_level": triggered,
    }


def _read_antigravity_threshold_5h() -> int:
    override = hub.load_local_override()
    thresholds = override.get("quota_thresholds")
    if not isinstance(thresholds, dict):
        return 0
    raw = thresholds.get("antigravity_5h_tokens")
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, float) and not raw.is_integer():
        return 0
    return _safe_nonneg_int(raw)


def _summarize_usage_safe(refresh: bool = False) -> dict[str, Any]:
    raw_summary: Any = None
    try:
        import usage_stats  # type: ignore

        if refresh:
            usage_stats.clear_cache()
        summarize_fn = getattr(usage_stats, "summarize_usage", None)
        if callable(summarize_fn):
            raw_summary = summarize_fn()
    except Exception:
        raw_summary = None

    if not isinstance(raw_summary, dict):
        raw_summary = {}

    raw_ag = raw_summary.get("antigravity")
    if not isinstance(raw_ag, dict):
        raw_ag = {}

    models_out: list[dict[str, Any]] = []
    raw_models = raw_ag.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            model_name = str(item.get("model") or "").strip()
            if not model_name:
                continue
            models_out.append({
                "model": model_name,
                "tokens_5h": _safe_nonneg_int(item.get("tokens_5h")),
                "tokens_24h": _safe_nonneg_int(item.get("tokens_24h")),
            })

    external_out: dict[str, dict[str, Any]] = {}
    raw_ext = raw_summary.get("external")
    if isinstance(raw_ext, dict):
        for agent_id, stats in raw_ext.items():
            aid = str(agent_id or "").strip()
            if not aid or not isinstance(stats, dict):
                continue
            external_out[aid] = {
                "dispatch_5h": _safe_nonneg_int(stats.get("dispatch_5h")),
                "dispatch_24h": _safe_nonneg_int(stats.get("dispatch_24h")),
                "duration_seconds_24h": _safe_nonneg_float(stats.get("duration_seconds_24h")),
                "tokens_5h": _safe_nonneg_int(stats.get("tokens_5h")),
                "tokens_24h": _safe_nonneg_int(stats.get("tokens_24h")),
                "tokens_estimated": stats.get("tokens_estimated") is True,
            }

    raw_quotas = raw_summary.get("quotas")
    return {
        "antigravity": {
            "tokens_5h": _safe_nonneg_int(raw_ag.get("tokens_5h")),
            "tokens_24h": _safe_nonneg_int(raw_ag.get("tokens_24h")),
            "cache_read_5h": _safe_nonneg_int(raw_ag.get("cache_read_5h")),
            "cache_read_24h": _safe_nonneg_int(raw_ag.get("cache_read_24h")),
            "models": models_out,
        },
        "external": external_out,
        "quotas": raw_quotas if isinstance(raw_quotas, dict) else {},
        "transcripts_scanned": _safe_nonneg_int(raw_summary.get("transcripts_scanned")),
    }


def _build_usage_state(refresh: bool = False) -> dict[str, Any]:
    summary = _summarize_usage_safe(refresh=refresh)
    ag = summary["antigravity"]
    threshold_5h = _read_antigravity_threshold_5h()
    quota_guard = _build_quota_guard_safe(summary.get("quotas"))
    # 有官方 5H 百分比时，over_threshold 以护栏触发黄/红为准，避免旧 Token 阈值误报
    if quota_guard.get("remaining_pct") is not None:
        over_threshold = str(quota_guard.get("triggered_level") or "green") in {"yellow", "red"}
    else:
        over_threshold = bool(threshold_5h > 0 and ag["tokens_5h"] > threshold_5h)
    return {
        "ok": True,
        "usage": {
            "antigravity": {
                "tokens_5h": ag["tokens_5h"],
                "tokens_24h": ag["tokens_24h"],
                "cache_read_5h": ag["cache_read_5h"],
                "cache_read_24h": ag["cache_read_24h"],
                "threshold_5h": threshold_5h,
                "over_threshold": over_threshold,
                "models": ag["models"],
            },
            "external": summary["external"],
            "quotas": summary["quotas"],
            "quota_guard": quota_guard,
            "transcripts_scanned": summary["transcripts_scanned"],
        },
        "quota_guard": quota_guard,
    }


def _resolve_effective_quota_fields(agent_id: str, manual_level: str) -> dict[str, Any]:
    state_fn = getattr(hub, "get_quota_level_state", None)
    if callable(state_fn):
        try:
            state = state_fn(agent_id)
            if isinstance(state, dict):
                effective = str(state.get("effective_level") or manual_level).strip().lower()
                if effective not in _VALID_QUOTA_LEVELS:
                    effective = manual_level
                return {
                    "effective_level": effective,
                    "auto_downgraded": bool(state.get("auto_downgraded", effective != manual_level)),
                }
        except Exception:
            pass
    level_fn = getattr(hub, "get_quota_level", None)
    effective = manual_level
    if callable(level_fn):
        try:
            raw = str(level_fn(agent_id) or manual_level).strip().lower()
            if raw in _VALID_QUOTA_LEVELS:
                effective = raw
        except Exception:
            effective = manual_level
    return {
        "effective_level": effective,
        "auto_downgraded": bool(effective != manual_level),
    }


def _build_quota_state() -> dict[str, Any]:
    registry = hub.load_registry()
    agent_ids = list((registry.get("agents") or {}).keys())
    override = hub.load_local_override()
    quota_levels = override.get("quota_levels")
    if not isinstance(quota_levels, dict):
        quota_levels = {}
    cooldowns = override.get("cooldowns")
    if not isinstance(cooldowns, dict):
        cooldowns = {}
    today_counts = _count_today_dispatches(agent_ids)
    now_ts = time.time()
    parse_cooldown_fn = getattr(hub, "parse_cooldown_until", _parse_cooldown_until)

    agents_quota: dict[str, dict[str, Any]] = {}
    for aid in agent_ids:
        raw_level = str(quota_levels.get(aid) or "green").strip().lower()
        level = raw_level if raw_level in _VALID_QUOTA_LEVELS else "green"
        until_raw = parse_cooldown_fn(cooldowns.get(aid))
        if math.isfinite(until_raw) and until_raw > now_ts:
            cooldown_until = int(until_raw)
            remaining_seconds = max(1, int(math.ceil(until_raw - now_ts)))
        else:
            cooldown_until = 0
            remaining_seconds = 0
        eff = _resolve_effective_quota_fields(aid, level)
        agents_quota[aid] = {
            "level": level,
            "effective_level": eff["effective_level"],
            "auto_downgraded": eff["auto_downgraded"],
            "cooldown_until": cooldown_until,
            "cooldown_remaining_seconds": remaining_seconds,
            "today_dispatch_count": today_counts.get(aid, 0),
            "auto_degrade": _get_auto_degrade_info_safe(aid),
        }
    return {"ok": True, "agents": agents_quota}


def _get_active_runs(limit: int = 30) -> dict[str, Any]:
    loader = getattr(hub, "load_active_runs", None)
    if callable(loader):
        try:
            data = loader(limit=limit)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"updated_at": "", "plan_id": None, "runs": []}


def _parse_run_ts(raw_val: Any, fallback: float = 0.0) -> float:
    """解析 active_runs 时间戳字段（优先数值，回退 ISO/本地时间字符串）。"""
    if raw_val is None or isinstance(raw_val, bool):
        return fallback
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
        return val if math.isfinite(val) and val > 0 else fallback
    text = str(raw_val).strip()
    if not text:
        return fallback
    try:
        val = float(text)
        return val if math.isfinite(val) and val > 0 else fallback
    except ValueError:
        pass
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        parsed = dt.datetime.fromisoformat(iso_text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        ts = parsed.timestamp()
        return ts if math.isfinite(ts) and ts > 0 else fallback
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            parsed = dt.datetime.strptime(text, fmt)
            parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
            ts = parsed.timestamp()
            return ts if math.isfinite(ts) and ts > 0 else fallback
        except ValueError:
            continue
    return fallback


def _normalize_lock_scope(run: dict[str, Any]) -> list[str]:
    scope: list[str] = []
    for key in ("lock_scope", "owned_files"):
        raw = run.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            text = str(item or "").strip()
            if text and text not in scope:
                scope.append(text)
    return scope


def _run_role(run: dict[str, Any]) -> str:
    for key in ("role", "capability", "task_id", "title"):
        text = str(run.get(key) or "").strip()
        if text:
            return text
    return ""


DEFAULT_LOCK_ALERT_MAX_AGE_SECONDS = 1800.0


def _build_locks_payload(
    limit: int = 200,
    alert_limit: int = 30,
    alert_max_age_seconds: float = DEFAULT_LOCK_ALERT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """从 active_runs 聚合持锁 / 等锁 / 卡死与锁超时告警。"""
    active_data = _get_active_runs(limit=max(1, int(limit)))
    runs = [r for r in (active_data.get("runs") or []) if isinstance(r, dict)]
    now_ts = time.time()

    active: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []

    for run in runs:
        status = str(run.get("status") or "").strip().lower()
        run_id = str(run.get("run_id") or "").strip()
        if not run_id:
            continue
        started_ts = _parse_run_ts(run.get("started_ts"), 0.0)
        if started_ts <= 0:
            started_ts = _parse_run_ts(run.get("started_at"), 0.0)
        elapsed = max(0.0, round(now_ts - started_ts, 1)) if started_ts > 0 else 0.0
        lock_scope = _normalize_lock_scope(run)
        agent = str(run.get("agent") or "").strip()
        role = _run_role(run)

        if status == "running":
            last_out = _parse_run_ts(run.get("last_output_ts"), 0.0)
            if last_out <= 0:
                last_out = _parse_run_ts(run.get("heartbeat_ts"), 0.0)
            if last_out <= 0:
                last_out = started_ts
            idle = max(0.0, round(now_ts - last_out, 1)) if last_out > 0 else 0.0
            pid_raw = run.get("pid")
            try:
                pid_val: int | None = int(pid_raw) if pid_raw is not None and not isinstance(pid_raw, bool) else None
            except (TypeError, ValueError):
                pid_val = None
            active.append({
                "run_id": run_id,
                "agent": agent,
                "role": role,
                "pid": pid_val,
                "lock_scope": lock_scope,
                "elapsed_seconds": elapsed,
                "idle_seconds": idle,
            })
        elif status == "waiting_lock":
            blocked_by = run.get("blocked_by")
            if blocked_by is None:
                blocked_clean: Any = None
            elif isinstance(blocked_by, list):
                blocked_clean = [str(x).strip() for x in blocked_by if str(x).strip()]
            else:
                blocked_clean = str(blocked_by).strip() or None
            waiting.append({
                "run_id": run_id,
                "agent": agent,
                "role": role,
                "lock_scope": lock_scope,
                "blocked_by": blocked_clean,
                "elapsed_seconds": elapsed,
            })
        elif status in ("stalled", "lock_timeout"):
            ended_ts = (
                _parse_run_ts(run.get("ended_ts"))
                or _parse_run_ts(run.get("finished_ts"))
                or _parse_run_ts(run.get("ended_at"))
                or _parse_run_ts(run.get("finished_at"))
                or started_ts
            )
            if (
                alert_max_age_seconds > 0
                and ended_ts > 0
                and now_ts - ended_ts > alert_max_age_seconds
            ):
                continue
            alert_elapsed = (
                max(0.0, round(ended_ts - started_ts, 1))
                if started_ts > 0 and ended_ts > 0
                else elapsed
            )
            alerts.append({
                "run_id": run_id,
                "agent": agent,
                "role": role,
                "status": status,
                "lock_scope": lock_scope,
                "blocked_by": run.get("blocked_by"),
                "elapsed_seconds": alert_elapsed,
                "error_code": str(run.get("error_code") or "").strip() or None,
                "error": str(run.get("error") or "").strip() or None,
                "ended_at": str(run.get("ended_at") or run.get("finished_at") or "").strip() or None,
                "started_at": str(run.get("started_at") or "").strip() or None,
                "sort_ts": ended_ts if ended_ts > 0 else started_ts,
            })

    alerts.sort(key=lambda item: float(item.get("sort_ts") or 0.0), reverse=True)
    trimmed_alerts: list[dict[str, Any]] = []
    for item in alerts[: max(0, int(alert_limit))]:
        cleaned = dict(item)
        cleaned.pop("sort_ts", None)
        trimmed_alerts.append(cleaned)

    return {
        "active": active,
        "waiting": waiting,
        "alerts": trimmed_alerts,
        "updated_at": str(active_data.get("updated_at") or ""),
    }


def _fallback_force_release_lock(run_id: str) -> bool:
    """hub.force_release_lock 不可用时，原子将对应记录标记为 abandoned。"""
    file_lock = getattr(hub, "_active_runs_file_lock", None)
    read_raw = getattr(hub, "_read_active_runs_raw", None)
    write_state = getattr(hub, "_write_active_runs_state", None)
    if not all(callable(fn) for fn in (file_lock, read_raw, write_state)):
        return False

    with file_lock():
        current = read_raw()
        runs = list(current.get("runs") or [])
        found = False
        now_ts = time.time()
        now_str = dt.datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
        for idx, existing in enumerate(runs):
            if not isinstance(existing, dict):
                continue
            if str(existing.get("run_id") or "").strip() != run_id:
                continue
            merged = dict(existing)
            started_ts = _parse_run_ts(merged.get("started_ts"), 0.0)
            if started_ts <= 0:
                started_ts = _parse_run_ts(merged.get("started_at"), now_ts)
            merged["status"] = "abandoned"
            merged["ended_at"] = now_str
            merged["finished_at"] = now_str
            merged["ended_ts"] = now_ts
            merged["duration_seconds"] = round(max(0.0, now_ts - started_ts), 2)
            merged["blocked_by"] = None
            merged["error_code"] = merged.get("error_code") or "FORCE_RELEASED"
            if not merged.get("error"):
                merged["error"] = "手动强制解锁（UI 兜底释放）"
            runs[idx] = merged
            found = True
            break
        if not found:
            return False
        write_state(runs, plan_id=current.get("plan_id"))
        return True


def _force_release_lock_safe(run_id: str) -> dict[str, Any]:
    clean_id = str(run_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "缺少 run_id"}

    fn = getattr(hub, "force_release_lock", None)
    if callable(fn):
        try:
            result = fn(clean_id)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "run_id": clean_id}
        if isinstance(result, bool):
            return {
                "ok": bool(result),
                "run_id": clean_id,
                "released": bool(result),
                "via": "hub.force_release_lock",
                "error": None if result else "未找到可释放的锁任务",
            }
        if isinstance(result, dict):
            payload = dict(result)
            payload.setdefault("ok", True)
            payload.setdefault("run_id", clean_id)
            payload.setdefault("via", "hub.force_release_lock")
            return payload
        return {
            "ok": True,
            "run_id": clean_id,
            "released": True,
            "via": "hub.force_release_lock",
            "result": result,
        }

    released = _fallback_force_release_lock(clean_id)
    return {
        "ok": released,
        "run_id": clean_id,
        "released": released,
        "via": "fallback_active_runs",
        "error": None if released else "未找到对应 run_id 或无法写入 active_runs.json",
    }


def _read_external_first(override: dict[str, Any] | None = None) -> bool:
    """读取 external_first 开关；缺省或非 bool 时默认 True（外部 CLI 优先）。"""
    data = override if isinstance(override, dict) else hub.load_local_override()
    raw = data.get("external_first", True)
    return True if not isinstance(raw, bool) else raw


_FAKE_RUN_ID_PREFIXES = ("test_lock_ui_release_", "http_lock_release_probe_")
_STALE_RUN_STATUSES = frozenset({"abandoned", "lock_timeout", "stalled"})
_COMPLETED_RUN_STATUSES = frozenset({
    "done",
    "failed",
    "timeout",
    "abandoned",
    "lock_timeout",
    "stalled",
})


def _reap_stale_locks_safe() -> list[str]:
    """安全调用 hub.reap_stale_locks，失败时静默返回空列表。"""
    fn = getattr(hub, "reap_stale_locks", None)
    if not callable(fn):
        return []
    try:
        released = fn()
    except Exception:
        return []
    if isinstance(released, list):
        return [str(item) for item in released if str(item or "").strip()]
    return []


def _is_fake_test_run_id(run_id: str) -> bool:
    clean = str(run_id or "").strip()
    return bool(clean) and any(clean.startswith(prefix) for prefix in _FAKE_RUN_ID_PREFIXES)


def _fallback_mutate_active_runs(
    mutator: Any,
) -> dict[str, Any] | None:
    """在 active_runs 文件锁内读-改-写；失败返回 None。"""
    file_lock = getattr(hub, "_active_runs_file_lock", None)
    read_raw = getattr(hub, "_read_active_runs_raw", None)
    write_state = getattr(hub, "_write_active_runs_state", None)
    if not all(callable(fn) for fn in (file_lock, read_raw, write_state)):
        return None
    with file_lock():
        current = read_raw()
        runs = [r for r in (current.get("runs") or []) if isinstance(r, dict)]
        result = mutator(runs)
        if not isinstance(result, dict):
            return None
        kept = result.get("runs")
        if not isinstance(kept, list):
            return None
        write_state(kept, plan_id=current.get("plan_id"))
        return result


def _fallback_delete_run(run_id: str) -> dict[str, Any]:
    """hub.delete_run 不可用时，原子从 active_runs.json 移除指定记录。"""
    removed = {"found": False}

    def _mutator(runs: list[dict[str, Any]]) -> dict[str, Any]:
        kept: list[dict[str, Any]] = []
        for item in runs:
            if str(item.get("run_id") or "").strip() == run_id:
                removed["found"] = True
                continue
            kept.append(item)
        return {"runs": kept, "deleted": removed["found"], "run_id": run_id}

    result = _fallback_mutate_active_runs(_mutator)
    if result is None:
        return {
            "ok": False,
            "run_id": run_id,
            "deleted": False,
            "error": "无法写入 active_runs.json",
        }
    return {
        "ok": bool(result.get("deleted")),
        "run_id": run_id,
        "deleted": bool(result.get("deleted")),
        "via": "fallback_active_runs",
        "error": None if result.get("deleted") else "未找到对应 run_id",
    }


def _delete_run_safe(run_id: str) -> dict[str, Any]:
    clean_id = str(run_id or "").strip()
    if not clean_id:
        return {"ok": False, "error": "缺少 run_id"}

    fn = getattr(hub, "delete_run", None)
    if callable(fn):
        try:
            result = fn(clean_id)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "run_id": clean_id}
        if isinstance(result, bool):
            return {
                "ok": bool(result),
                "run_id": clean_id,
                "deleted": bool(result),
                "via": "hub.delete_run",
                "error": None if result else "未找到对应 run_id",
            }
        if isinstance(result, dict):
            payload = dict(result)
            payload.setdefault("ok", True)
            payload.setdefault("run_id", clean_id)
            payload.setdefault("via", "hub.delete_run")
            return payload
        return {
            "ok": True,
            "run_id": clean_id,
            "deleted": True,
            "via": "hub.delete_run",
            "result": result,
        }

    return _fallback_delete_run(clean_id)


def _run_matches_prune_mode(run: dict[str, Any], mode: str) -> bool:
    run_id = str(run.get("run_id") or "").strip()
    status = str(run.get("status") or "").strip().lower()
    if _is_fake_test_run_id(run_id):
        return True
    if mode == "stale":
        return status in _STALE_RUN_STATUSES
    if mode == "completed":
        return status in _COMPLETED_RUN_STATUSES
    return False


def _fallback_prune_runs(mode: str) -> dict[str, Any]:
    """hub.prune_runs 不可用时，原子清理无效或已完成历史记录。"""
    removed_ids: list[str] = []

    def _mutator(runs: list[dict[str, Any]]) -> dict[str, Any]:
        kept: list[dict[str, Any]] = []
        for item in runs:
            run_id = str(item.get("run_id") or "").strip()
            if _run_matches_prune_mode(item, mode):
                if run_id:
                    removed_ids.append(run_id)
                continue
            kept.append(item)
        return {
            "runs": kept,
            "removed": list(removed_ids),
            "removed_count": len(removed_ids),
            "mode": mode,
        }

    result = _fallback_mutate_active_runs(_mutator)
    if result is None:
        return {
            "ok": False,
            "mode": mode,
            "removed": [],
            "removed_count": 0,
            "error": "无法写入 active_runs.json",
        }
    return {
        "ok": True,
        "mode": mode,
        "removed": list(result.get("removed") or []),
        "removed_count": int(result.get("removed_count") or 0),
        "via": "fallback_active_runs",
    }


def _prune_runs_safe(mode: str) -> dict[str, Any]:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in ("stale", "completed"):
        return {"ok": False, "error": "mode 仅支持 stale 或 completed"}

    fn = getattr(hub, "prune_runs", None)
    if callable(fn):
        try:
            result = fn(clean_mode)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "mode": clean_mode}
        if isinstance(result, dict):
            payload = dict(result)
            payload.setdefault("ok", True)
            payload.setdefault("mode", clean_mode)
            payload.setdefault("via", "hub.prune_runs")
            return payload
        if isinstance(result, list):
            return {
                "ok": True,
                "mode": clean_mode,
                "removed": [str(item) for item in result],
                "removed_count": len(result),
                "via": "hub.prune_runs",
            }
        return {
            "ok": True,
            "mode": clean_mode,
            "via": "hub.prune_runs",
            "result": result,
        }

    return _fallback_prune_runs(clean_mode)


def _build_status_payload() -> dict[str, Any]:
    # 组装 locks / runs 前先清理僵尸锁，避免死进程继续显示为 active
    _reap_stale_locks_safe()
    return {
        "ok": True,
        "external_first": _read_external_first(),
        "locks": _build_locks_payload(),
        "runs": _get_active_runs(limit=30),
    }


def _build_full_state(host_override: str | None = None) -> dict[str, Any]:
    active_host = hub.resolve_host(host_override)
    probe = hub.probe_agents(host=active_host)
    plan = hub.compute_plan(host=active_host)
    routing = hub.load_routing()
    override = hub.load_local_override()
    quota_state = _build_quota_state()
    # 确保 /api/state 的每个 agent 都带 effective_level / auto_downgraded
    probe_agents = probe.get("agents") if isinstance(probe, dict) else None
    if isinstance(probe_agents, dict):
        for aid, info in probe_agents.items():
            if not isinstance(info, dict):
                continue
            q = (quota_state.get("agents") or {}).get(aid) if isinstance(quota_state, dict) else None
            if isinstance(q, dict):
                info.setdefault("effective_level", q.get("effective_level") or info.get("quota_level") or "green")
                info.setdefault("auto_downgraded", bool(q.get("auto_downgraded", False)))
                info.setdefault("manual_level", q.get("level") or "green")
            else:
                manual = str(info.get("manual_level") or info.get("quota_level") or "green")
                eff = _resolve_effective_quota_fields(str(aid), manual if manual in _VALID_QUOTA_LEVELS else "green")
                info.setdefault("effective_level", eff["effective_level"])
                info.setdefault("auto_downgraded", eff["auto_downgraded"])
                info.setdefault("manual_level", manual if manual in _VALID_QUOTA_LEVELS else "green")
    return {
        "ok": True,
        "external_first": _read_external_first(override),
        "probe": probe,
        "plan": plan,
        "routing": routing,
        "local_override": override,
        "quota": quota_state,
        "handoff": hub.read_handoff(),
        "runs": hub.list_recent_runs(limit=25),
        "active_runs": _get_active_runs(limit=30),
    }


class HubUIHandler(BaseHTTPRequestHandler):
    server_version = "AgentHubUI/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # 精简终端日志
        sys.stdout.write(f"[agent-hub-ui] {self.address_string()} - {fmt % args}\n")

    def _is_trusted_proxy_peer(self, cfg: dict[str, Any]) -> bool:
        if not cfg.get("trust_proxy"):
            return False
        peer_ip = (self.client_address[0] or "").strip()
        return peer_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _get_client_ip(self, cfg: dict[str, Any]) -> str:
        if self._is_trusted_proxy_peer(cfg):
            real_ip = (self.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
        return (self.client_address[0] or "unknown").strip()

    def _get_request_scheme(self, cfg: dict[str, Any]) -> str:
        if self._is_trusted_proxy_peer(cfg):
            proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
            if proto in ("http", "https"):
                return proto
        return "http"

    def _should_set_secure_cookie(self, cfg: dict[str, Any]) -> bool:
        if cfg.get("cookie_secure"):
            return True
        return self._get_request_scheme(cfg) == "https"

    def _get_session_token(self) -> str:
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            return ""
        morsel = cookie.get(_SESSION_COOKIE_NAME)
        return morsel.value if morsel else ""

    def _get_authenticated_user(self, cfg: dict[str, Any]) -> str | None:
        if not cfg.get("enabled"):
            return "local"
        return _get_session_user(self._get_session_token())

    def _build_session_cookie(self, token: str, *, max_age: int, secure: bool) -> str:
        parts = [
            f"{_SESSION_COOKIE_NAME}={token}",
            "HttpOnly",
            "SameSite=Lax",
            "Path=/",
            f"Max-Age={max_age}",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def _verify_same_origin(self, cfg: dict[str, Any]) -> bool:
        req_scheme = self._get_request_scheme(cfg)
        host_tuple = _parse_host_header(self.headers.get("Host") or "", req_scheme)
        if host_tuple is None:
            return False
        raw_source = self.headers.get("Origin")
        if raw_source is None:
            raw_source = self.headers.get("Referer")
        if raw_source is None:
            return False
        origin_tuple = _parse_origin_tuple(raw_source)
        if origin_tuple is None:
            return False
        return origin_tuple == (req_scheme, host_tuple[0], host_tuple[1])

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html_text: str, status: int = 200) -> None:
        raw = html_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self, max_bytes: int = _DEFAULT_MAX_BODY_BYTES) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > max_bytes:
            raise PayloadTooLargeError(f"请求体超过上限 ({max_bytes} 字节)")
        if length <= 0:
            return {}
        raw_bytes = self.rfile.read(length)
        if len(raw_bytes) > max_bytes:
            raise PayloadTooLargeError(f"请求体超过上限 ({max_bytes} 字节)")
        raw = raw_bytes.decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        cfg = _get_auth_config()
        auth_enabled = bool(cfg.get("enabled"))
        authed_user = self._get_authenticated_user(cfg)

        try:
            if path in ("/", "/index.html"):
                if auth_enabled and not authed_user:
                    self._send_html(_render_login_html(), status=200)
                    return
                if not UI_INDEX_PATH.exists():
                    self._send_json(500, {"ok": False, "error": f"UI 文件缺失: {UI_INDEX_PATH}"})
                    return
                self._send_html(UI_INDEX_PATH.read_text(encoding="utf-8"))
                return

            if path == "/api/health":
                self._send_json(200, {"ok": True, "service": "agent-hub-ui"})
                return

            if path == "/api/auth/me":
                self._send_json(200, {
                    "ok": True,
                    "auth_enabled": auth_enabled,
                    "authenticated": bool(authed_user) if auth_enabled else True,
                    "user": authed_user if auth_enabled else None,
                })
                return

            if auth_enabled and not authed_user:
                self._send_json(401, {"ok": False, "error": "未登录或会话已失效"})
                return

            if path == "/api/status":
                self._send_json(200, _build_status_payload())
                return

            if path == "/api/state":
                host_param = (qs.get("host") or [None])[0]
                self._send_json(200, _build_full_state(host_param))
                return

            if path == "/api/quota":
                self._send_json(200, _build_quota_state())
                return

            if path == "/api/worktrees":
                list_worktrees = getattr(hub, "list_worktrees", None)
                worktrees = list_worktrees() if callable(list_worktrees) else []
                self._send_json(200, {"ok": True, "worktrees": worktrees})
                return

            if path == "/api/usage":
                refresh = qs.get("refresh", [""])[0].lower() in ("1", "true")
                self._send_json(200, _build_usage_state(refresh=refresh))
                return

            if path == "/api/progress":
                self._send_json(200, hub.list_progress_items())
                return

            if path.startswith("/api/runs/"):
                name = urllib.parse.unquote(path[len("/api/runs/"):]).strip()
                if not name or "/" in name or "\\" in name or ".." in name:
                    self._send_json(400, {"ok": False, "error": "非法日志文件名"})
                    return
                log_file = hub.RUNS_DIR / name
                if not log_file.exists():
                    self._send_json(404, {"ok": False, "error": "日志文件不存在"})
                    return
                self._send_json(200, {
                    "ok": True,
                    "name": name,
                    "content": log_file.read_text(encoding="utf-8", errors="replace"),
                })
                return

            self._send_json(404, {"ok": False, "error": f"未找到路由: {path}"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        cfg = _get_auth_config()
        auth_enabled = bool(cfg.get("enabled"))

        if auth_enabled:
            if not self._verify_same_origin(cfg):
                self._send_json(403, {"ok": False, "error": "跨站请求已被拦截"})
                return
        elif self.headers.get("Origin") is not None or self.headers.get("Referer") is not None:
            if not self._verify_same_origin(cfg):
                self._send_json(403, {"ok": False, "error": "跨站请求已被拦截"})
                return

        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if int(self.headers.get("Content-Length") or 0) > 0 and ctype != "application/json":
            self._send_json(415, {"ok": False, "error": "Content-Type 必须为 application/json"})
            return

        max_bytes = _LOGIN_MAX_BODY_BYTES if path == "/api/auth/login" else _DEFAULT_MAX_BODY_BYTES
        try:
            body = self._read_json_body(max_bytes=max_bytes)
        except PayloadTooLargeError as exc:
            self._send_json(413, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"JSON 解析失败: {exc}"})
            return

        try:
            if path == "/api/auth/login":
                if not auth_enabled:
                    self._send_json(200, {"ok": True, "auth_enabled": False, "user": None})
                    return
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                client_ip = self._get_client_ip(cfg)
                if not _try_acquire_login_slot(client_ip):
                    self._send_json(429, {"ok": False, "error": "登录尝试过于频繁，请稍后再试"})
                    return
                username = str(body.get("username") or "").strip()
                password = str(body.get("password") or "")
                user_ok = hmac.compare_digest(username.encode("utf-8"), str(cfg["user"]).encode("utf-8"))
                pass_ok = _verify_password(password, cfg) if password else False
                if not (user_ok and pass_ok):
                    self._send_json(401, {"ok": False, "error": "用户名或密码错误"})
                    return
                _clear_login_failures(client_ip)
                token = _create_session(username)
                cookie_val = self._build_session_cookie(
                    token,
                    max_age=_SESSION_TTL_SECONDS,
                    secure=self._should_set_secure_cookie(cfg),
                )
                self._send_json(
                    200,
                    {"ok": True, "auth_enabled": True, "user": username},
                    extra_headers=[("Set-Cookie", cookie_val)],
                )
                return

            if path == "/api/auth/logout":
                token = self._get_session_token()
                if token:
                    _revoke_session(token)
                clear_cookie = self._build_session_cookie(
                    "",
                    max_age=0,
                    secure=self._should_set_secure_cookie(cfg),
                )
                self._send_json(
                    200,
                    {"ok": True},
                    extra_headers=[("Set-Cookie", clear_cookie)],
                )
                return

            if auth_enabled and not self._get_authenticated_user(cfg):
                self._send_json(401, {"ok": False, "error": "未登录或会话已失效"})
                return
            if path == "/api/external-first":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                if "enabled" not in body:
                    self._send_json(400, {"ok": False, "error": "缺少 enabled 字段"})
                    return
                raw_enabled = body.get("enabled")
                if not isinstance(raw_enabled, bool):
                    self._send_json(400, {"ok": False, "error": "enabled 必须为 true 或 false"})
                    return

                def _mutate_external_first(override: dict[str, Any]) -> None:
                    override["external_first"] = raw_enabled

                override = hub.update_local_override(_mutate_external_first)
                self._send_json(200, {
                    "ok": True,
                    "external_first": _read_external_first(override),
                })
                return

            if path == "/api/config/host":
                def _mutate_host(override: dict[str, Any]) -> None:
                    if body.get("default_host"):
                        override["default_host"] = str(body["default_host"]).strip()
                    if body.get("machine_label"):
                        override["machine_label"] = str(body["machine_label"]).strip()

                override = hub.update_local_override(_mutate_host)
                self._send_json(200, _build_full_state(override.get("default_host")))
                return

            if path == "/api/config/agent-toggle":
                agent_id = str(body.get("agent_id") or "").strip()
                disabled_flag = bool(body.get("disabled"))
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return

                def _mutate_toggle(override: dict[str, Any]) -> None:
                    disabled = set(override.get("disabled_agents") or [])
                    if disabled_flag:
                        disabled.add(agent_id)
                    else:
                        disabled.discard(agent_id)
                    override["disabled_agents"] = sorted(disabled)

                hub.update_local_override(_mutate_toggle)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/config/agent-capabilities":
                agent_id = str(body.get("agent_id") or "").strip()
                caps = [str(c).strip() for c in (body.get("capabilities") or []) if str(c).strip()]
                scope_mode = str(body.get("save_scope") or "local")  # local | repo
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return
                if scope_mode == "repo":
                    registry = hub.load_registry()
                    if agent_id not in (registry.get("agents") or {}):
                        self._send_json(404, {"ok": False, "error": f"未找到智能体: {agent_id}"})
                        return
                    registry["agents"][agent_id]["capabilities"] = caps
                    hub.save_registry(registry)
                    # 同时清除本机针对它的覆盖，确保仓库配置生效
                    _update_override_section_entry("agent_capabilities_overrides", agent_id, remove=True)
                else:
                    _update_override_section_entry("agent_capabilities_overrides", agent_id, caps)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/config/agent-weight":
                agent_id = str(body.get("agent_id") or "").strip()
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return
                try:
                    hub.set_agent_weight(agent_id, body.get("weight"), body.get("save_scope", "local"))
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                except KeyError:
                    self._send_json(404, {"ok": False, "error": f"未找到智能体: {agent_id}"})
                    return
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/config/agent-concurrency":
                agent_id = str(body.get("agent_id") or "").strip()
                raw_mc = body.get("max_concurrency")
                scope_mode = str(body.get("save_scope") or "local").strip()  # local | repo
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return
                if isinstance(raw_mc, bool):
                    self._send_json(400, {"ok": False, "error": "max_concurrency 必须为 1~8 的整数"})
                    return
                try:
                    max_concurrency = int(raw_mc)
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "max_concurrency 必须为 1~8 的整数"})
                    return
                if max_concurrency < 1 or max_concurrency > 8:
                    self._send_json(400, {"ok": False, "error": "max_concurrency 必须在 1~8 之间"})
                    return
                if scope_mode == "repo":
                    registry = hub.load_registry()
                    if agent_id not in (registry.get("agents") or {}):
                        self._send_json(404, {"ok": False, "error": f"未找到智能体: {agent_id}"})
                        return
                    registry["agents"][agent_id]["max_concurrency"] = max_concurrency
                    hub.save_registry(registry)
                    _update_override_section_entry("agent_concurrency_overrides", agent_id, remove=True)
                else:
                    _update_override_section_entry("agent_concurrency_overrides", agent_id, max_concurrency)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/plan/schedule":
                plan_spec = body.get("plan")
                if not isinstance(plan_spec, dict) or not plan_spec:
                    self._send_json(200, {"ok": False, "error": "plan 必须为非空 JSON 对象"})
                    return
                schedule_fn = getattr(hub, "schedule_plan", None)
                if not callable(schedule_fn):
                    self._send_json(200, {"ok": False, "error": "调度内核 schedule_plan 暂未就绪，请稍后重试"})
                    return
                try:
                    scheduled = schedule_fn(plan_spec, host=body.get("host"))
                except Exception as exc:
                    self._send_json(200, {"ok": False, "error": f"DAG 调度预演失败: {exc}"})
                    return
                if isinstance(scheduled, dict):
                    payload = dict(scheduled)
                    payload.setdefault("ok", True)
                    self._send_json(200, payload)
                else:
                    self._send_json(200, {"ok": False, "error": "schedule_plan 返回格式异常"})
                return

            if path == "/api/plan/run":
                plan_spec = body.get("plan")
                host_val = body.get("host")
                dry_run = bool(body.get("dry_run", False))
                if not isinstance(plan_spec, dict) or not plan_spec:
                    self._send_json(200, {"ok": False, "error": "plan 必须为非空 JSON 对象"})
                    return
                schedule_fn = getattr(hub, "schedule_plan", None)
                run_plan_fn = getattr(hub, "run_plan", None)
                if not callable(run_plan_fn) or not callable(schedule_fn):
                    self._send_json(200, {"ok": False, "error": "调度内核 run_plan / schedule_plan 暂未就绪，请稍后重试"})
                    return
                if dry_run:
                    try:
                        exit_code, res = run_plan_fn(plan_spec, host=host_val, dry_run=True)
                    except Exception as exc:
                        self._send_json(200, {"ok": False, "error": f"预演执行失败: {exc}"})
                        return
                    self._send_json(200, {"ok": True, "exit_code": exit_code, "result": res})
                    return

                try:
                    scheduled = schedule_fn(plan_spec, host=host_val)
                except Exception as exc:
                    self._send_json(200, {"ok": False, "error": f"DAG 校验失败: {exc}"})
                    return
                if not isinstance(scheduled, dict) or not scheduled.get("ok", True):
                    err = scheduled.get("error") if isinstance(scheduled, dict) else "DAG 调度校验失败"
                    self._send_json(200, {"ok": False, "error": err or "DAG 调度校验失败", "schedule": scheduled})
                    return

                plan_id = scheduled.get("plan_id")

                def _bg_run_plan() -> None:
                    try:
                        run_plan_fn(plan_spec, host=host_val, dry_run=False)
                    except Exception as bg_exc:
                        sys.stderr.write(f"[agent-hub-ui] background run_plan error ({plan_id}): {bg_exc}\n")

                worker = threading.Thread(
                    target=_bg_run_plan,
                    name=f"agent-hub-plan-{plan_id or 'bg'}",
                    daemon=True,
                )
                worker.start()
                self._send_json(200, {
                    "ok": True,
                    "started": True,
                    "plan_id": plan_id,
                    "schedule": scheduled,
                })
                return

            if path == "/api/agents/add":
                agent_id = str(body.get("agent_id") or "").strip().lower()
                display_name = str(body.get("display_name") or "").strip()
                detect_cmd = str(body.get("detect_command") or "").strip()
                dispatch_cmd_raw = str(body.get("dispatch_cmd") or "").strip()
                caps = [str(c).strip() for c in (body.get("capabilities") or []) if str(c).strip()]
                description = str(body.get("description") or "").strip()

                if not agent_id or not display_name:
                    self._send_json(400, {"ok": False, "error": "agent_id 和显示名称不能为空"})
                    return
                registry = hub.load_registry()
                agents = registry.setdefault("agents", {})
                dispatch_list = [p for p in dispatch_cmd_raw.split(" ") if p] if dispatch_cmd_raw else None
                agents[agent_id] = {
                    "display_name": display_name,
                    "kind": "cli" if dispatch_list else "host_or_cli",
                    "description": description or "自定义接入智能体",
                    "detect_commands": [detect_cmd] if detect_cmd else [],
                    "dispatch_cmd": dispatch_list,
                    "capabilities": caps or ["backend"],
                }
                hub.save_registry(registry)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/roles/save":
                role_id = str(body.get("role_id") or "").strip().lower()
                title = str(body.get("title") or "").strip()
                scope = [s.strip() for s in (body.get("scope") or []) if str(s).strip()]
                prefer = [p.strip() for p in (body.get("prefer") or []) if str(p).strip()]
                save_scope = str(body.get("save_scope") or "repo")  # repo | local
                if not role_id or not prefer:
                    self._send_json(400, {"ok": False, "error": "role_id 和路由优先级不能为空"})
                    return
                if save_scope == "local":
                    _update_override_section_entry("role_prefer_overrides", role_id, prefer)
                else:
                    routing = hub.load_routing()
                    roles = routing.setdefault("roles", {})
                    existing = roles.get(role_id) or {}
                    roles[role_id] = {
                        "title": title or existing.get("title") or role_id,
                        "prefer": prefer,
                        "scope": scope if scope else existing.get("scope", []),
                        "readonly_only": bool(existing.get("readonly_only", False)),
                    }
                    hub.save_routing(routing)
                    # 清掉该角色旧的本机覆盖，使公共配置立刻生效
                    _update_override_section_entry("role_prefer_overrides", role_id, remove=True)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/dispatch":
                role = str(body.get("role") or "").strip()
                prompt = str(body.get("prompt") or "").strip()
                host_val = body.get("host")
                forced_agent = str(body.get("forced_agent") or "").strip() or None
                dry_run = bool(body.get("dry_run", True))
                if not role or not prompt:
                    self._send_json(400, {"ok": False, "error": "角色和任务说明不能为空"})
                    return
                _, result = hub.execute_dispatch(
                    role=role,
                    prompt=prompt,
                    host=host_val,
                    forced_agent=forced_agent,
                    dry_run=dry_run,
                )
                self._send_json(200, {"ok": True, "dispatch_result": result, "runs": hub.list_recent_runs(25)})
                return

            if path == "/api/handoff":
                content = body.get("content")
                if isinstance(content, str):
                    hub.HANDOFF_PATH.parent.mkdir(parents=True, exist_ok=True)
                    hub.HANDOFF_PATH.write_bytes(content.encode("utf-8"))
                    self._send_json(200, {"ok": True, "content": content, "path": str(hub.HANDOFF_PATH)})
                    return

                note = str(body.get("note") or "").strip()
                if not note:
                    self._send_json(400, {"ok": False, "error": "交接说明不能为空"})
                    return
                res = hub.write_handoff(note=note, host=body.get("host"))
                self._send_json(200, {"ok": True, "handoff_result": res})
                return

            if path == "/api/quota/level":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                agent_id = str(body.get("agent") or "").strip()
                level = str(body.get("level") or "").strip().lower()
                registry = hub.load_registry()
                known_agents = registry.get("agents") or {}
                if not agent_id or agent_id not in known_agents:
                    self._send_json(400, {"ok": False, "error": f"未知 agent: {agent_id or '(空)'}"})
                    return
                if level not in _VALID_QUOTA_LEVELS:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"非法 level: {level or '(空)'}，仅支持 green/yellow/red"},
                    )
                    return
                _update_override_section_entry("quota_levels", agent_id, level)
                self._send_json(200, _build_quota_state())
                return

            if path == "/api/quota/clear-cooldown":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                agent_id = str(body.get("agent") or "").strip()
                registry = hub.load_registry()
                known_agents = registry.get("agents") or {}
                if not agent_id or agent_id not in known_agents:
                    self._send_json(400, {"ok": False, "error": f"未知 agent: {agent_id or '(空)'}"})
                    return
                _update_override_section_entry("cooldowns", agent_id, 0)
                self._send_json(200, _build_quota_state())
                return

            if path == "/api/usage/threshold":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                if "antigravity_5h_tokens" not in body or body.get("antigravity_5h_tokens") is None:
                    self._send_json(400, {"ok": False, "error": "缺少 antigravity_5h_tokens 字段"})
                    return
                raw_threshold = body.get("antigravity_5h_tokens")
                if not isinstance(raw_threshold, int) or isinstance(raw_threshold, bool):
                    self._send_json(400, {"ok": False, "error": "antigravity_5h_tokens 必须为非负整数"})
                    return
                if raw_threshold < 0:
                    self._send_json(400, {"ok": False, "error": "antigravity_5h_tokens 不能为负数"})
                    return
                _update_override_section_entry("quota_thresholds", "antigravity_5h_tokens", raw_threshold)
                self._send_json(200, _build_usage_state())
                return

            worktree_actions = {
                "/api/worktrees/merge": "merge_worktree",
                "/api/worktrees/discard": "discard_worktree",
                "/api/worktrees/prune": "prune_worktrees",
            }
            if path in worktree_actions:
                action_name = worktree_actions[path]
                args = ()
                if action_name != "prune_worktrees":
                    run_id = body.get("run_id") if isinstance(body, dict) else None
                    if not isinstance(run_id, str) or not run_id.strip():
                        self._send_json(400, {"ok": False, "error": "run_id 必须为非空字符串"})
                        return
                    args = (run_id.strip(),)
                action = getattr(hub, action_name, None)
                if not callable(action):
                    self._send_json(501, {"ok": False, "error": "当前调度内核暂不支持此 Worktree 操作"})
                    return
                result = action(*args)
                status_code = 409 if result.get("error_code") == "MERGE_CONFLICT" else 200
                self._send_json(status_code, result)
                return

            if path == "/api/locks/release":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                run_id = str(body.get("run_id") or "").strip()
                if not run_id:
                    self._send_json(400, {"ok": False, "error": "缺少 run_id"})
                    return
                result = _force_release_lock_safe(run_id)
                status_code = 200 if result.get("ok") else 404
                if result.get("ok"):
                    result = {
                        **result,
                        "locks": _build_locks_payload(),
                    }
                self._send_json(status_code, result)
                return

            if path == "/api/runs/delete":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                run_id = str(body.get("run_id") or "").strip()
                if not run_id:
                    self._send_json(400, {"ok": False, "error": "缺少 run_id"})
                    return
                result = _delete_run_safe(run_id)
                status_code = 200 if result.get("ok") else 404
                if result.get("ok"):
                    result = {
                        **result,
                        "locks": _build_locks_payload(),
                        "runs": _get_active_runs(limit=30),
                    }
                self._send_json(status_code, result)
                return

            if path == "/api/runs/clear":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                mode = str(body.get("mode") or "").strip().lower()
                if mode not in ("stale", "completed"):
                    self._send_json(400, {"ok": False, "error": "mode 仅支持 stale 或 completed"})
                    return
                result = _prune_runs_safe(mode)
                status_code = 200 if result.get("ok") else 500
                if result.get("ok"):
                    result = {
                        **result,
                        "locks": _build_locks_payload(),
                        "runs": _get_active_runs(limit=30),
                    }
                self._send_json(status_code, result)
                return

            if path == "/api/progress/clear":
                if body is None:
                    body = {}
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                raw_id = body.get("id")
                mode = str(body.get("mode") or "").strip().lower()
                task_id: str | None = None
                if raw_id is not None and str(raw_id).strip():
                    # 含冒号的 run_id（如 subagent:call_xxx）原样透传，由 clear_progress 清理 active_runs 僵尸项
                    task_id = str(raw_id).strip()
                elif mode and mode not in ("finished", "completed", "done"):
                    self._send_json(400, {"ok": False, "error": "mode 仅支持 finished（或省略）"})
                    return
                try:
                    removed = hub.clear_progress(task_id)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, {"ok": True, "removed": removed})
                return

            self._send_json(404, {"ok": False, "error": f"未知接口: {path}"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})


def main() -> int:
    parser = argparse.ArgumentParser(description=".agent-hub 本地可视化中控服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8200, help="监听端口（默认 8200）")
    args = parser.parse_args()

    try:
        global _AUTH_CONFIG_CACHE
        _AUTH_CONFIG_CACHE = load_auth_config()
    except AuthConfigError as exc:
        print(f"[Agent Hub] 鉴权配置错误，拒绝启动: {exc}", file=sys.stderr)
        return 1

    httpd = ThreadingHTTPServer((args.host, args.port), HubUIHandler)
    print(f"Agent Hub 中控面板已启动: http://{args.host}:{args.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nAgent Hub 中控面板已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
