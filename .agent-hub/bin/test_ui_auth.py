#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent Hub UI 会话鉴权、CSRF、限流与 fail-closed 启动校验测试。"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import ui_server  # noqa: E402


def _make_pbkdf2_hash(password: str, iterations: int = 100000, salt_hex: str = "00112233445566778899aabbccddeeff") -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iterations)
    return f"pbkdf2_sha256${iterations}${salt_hex}${dk.hex()}"


def _start_test_server(env_overrides: dict[str, str | None]):
    saved = {k: os.environ.get(k) for k in env_overrides}
    for k, v in env_overrides.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

    ui_server._AUTH_CONFIG_CACHE = ui_server.load_auth_config()
    with ui_server._AUTH_LOCK:
        ui_server._SESSIONS.clear()
        ui_server._LOGIN_FAILURES.clear()

    httpd = ui_server.ThreadingHTTPServer(("127.0.0.1", 0), ui_server.HubUIHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def _cleanup() -> None:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        ui_server._AUTH_CONFIG_CACHE = None

    return port, _cleanup


def _request(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers = dict(headers or {})
    raw_body: bytes | None = None
    if isinstance(body, dict):
        raw_body = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, bytes):
        raw_body = body
    conn.request(method, path, body=raw_body, headers=req_headers)
    resp = conn.getresponse()
    data = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    set_cookies = resp.headers.get_all("Set-Cookie") or []
    conn.close()
    return resp.status, resp_headers, set_cookies, data


class TestUiAuthConfig(unittest.TestCase):
    def test_partial_or_invalid_hash_fails_closed(self) -> None:
        script = str(BIN_DIR / "ui_server.py")
        cases = [
            {"HUB_AUTH_USER": "admin", "HUB_AUTH_PASS_HASH": ""},
            {"HUB_AUTH_USER": "", "HUB_AUTH_PASS_HASH": _make_pbkdf2_hash("secret123")},
            {"HUB_AUTH_USER": "admin", "HUB_AUTH_PASS_HASH": "pbkdf2_sha256$1000$aa$bb"},
            {"HUB_AUTH_USER": "admin", "HUB_AUTH_PASS_HASH": "pbkdf2_sha256$100000$aa$bb"},
            {"HUB_AUTH_USER": "admin", "HUB_AUTH_PASS_HASH": "pbkdf2_sha256$100000$zz$bb"},
        ]
        for extra in cases:
            env = os.environ.copy()
            env.update(extra)
            proc = subprocess.run(
                [sys.executable, script, "--port", "0"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertNotEqual(proc.returncode, 0)


class TestUiNoAuthMode(unittest.TestCase):
    def test_no_auth_mode_works(self) -> None:
        port, cleanup = _start_test_server(
            {"HUB_AUTH_USER": None, "HUB_AUTH_PASS_HASH": None, "HUB_TRUST_PROXY": None, "HUB_COOKIE_SECURE": None}
        )
        try:
            st, _, _, data = _request(port, "GET", "/api/auth/me")
            self.assertEqual(st, 200)
            payload = json.loads(data.decode("utf-8"))
            self.assertFalse(payload["auth_enabled"])
            st_status, _, _, _ = _request(port, "GET", "/api/status")
            self.assertEqual(st_status, 200)
        finally:
            cleanup()


class TestUiAuthFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.port, self.cleanup = _start_test_server(
            {
                "HUB_AUTH_USER": "admin",
                "HUB_AUTH_PASS_HASH": _make_pbkdf2_hash("pass123456"),
                "HUB_TRUST_PROXY": None,
                "HUB_COOKIE_SECURE": None,
            }
        )
        self.origin = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.cleanup()

    def test_unauthenticated_access_and_login_page(self) -> None:
        st, hdrs, _, data = _request(self.port, "GET", "/")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        html_text = data.decode("utf-8")
        self.assertIn("Agent Hub 调度面板", html_text)
        self.assertNotIn("renderActiveRuns", html_text)

        for path in ("/api/status", "/api/state", "/nonexistent-static.js"):
            st_blocked, _, _, _ = _request(self.port, "GET", path)
            self.assertEqual(st_blocked, 401, f"expected 401 for {path}")

    def test_login_logout_replay_and_forged_cookie(self) -> None:
        st_bad, _, _, _ = _request(
            self.port,
            "POST",
            "/api/auth/login",
            body={"username": "admin", "password": "wrong"},
            headers={"Origin": self.origin},
        )
        self.assertEqual(st_bad, 401)

        st_forged, _, _, _ = _request(
            self.port,
            "GET",
            "/api/status",
            headers={"Cookie": "hub_session=forged-token"},
        )
        self.assertEqual(st_forged, 401)

        st_ok, _, cookies, _ = _request(
            self.port,
            "POST",
            "/api/auth/login",
            body={"username": "admin", "password": "pass123456"},
            headers={"Origin": self.origin},
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(cookies)
        cookie_pair = cookies[0].split(";", 1)[0]
        self.assertIn("HttpOnly", cookies[0])
        self.assertIn("SameSite=Lax", cookies[0])

        st_authed, _, _, _ = _request(self.port, "GET", "/api/status", headers={"Cookie": cookie_pair})
        self.assertEqual(st_authed, 200)

        st_out, _, clear_cookies, _ = _request(
            self.port,
            "POST",
            "/api/auth/logout",
            body={},
            headers={"Origin": self.origin, "Cookie": cookie_pair},
        )
        self.assertEqual(st_out, 200)
        self.assertIn("Max-Age=0", clear_cookies[0])

        st_replay, _, _, _ = _request(self.port, "GET", "/api/status", headers={"Cookie": cookie_pair})
        self.assertEqual(st_replay, 401)

    def test_csrf_same_origin_checks(self) -> None:
        bad_headers_list = [
            {},
            {"Origin": "null"},
            {"Origin": f"https://127.0.0.1:{self.port}"},
            {"Origin": "http://127.0.0.1:9999"},
            {"Referer": "http://evil.example.com/"},
        ]
        for hdrs in bad_headers_list:
            st, _, _, _ = _request(
                self.port,
                "POST",
                "/api/auth/login",
                body={"username": "admin", "password": "pass123456"},
                headers=hdrs,
            )
            self.assertEqual(st, 403, f"expected 403 for {hdrs}")

    def test_login_body_limit_and_spoofed_real_ip_rate_limit(self) -> None:
        oversized = b'{"username":"admin","password":"' + (b"a" * 4500) + b'"}'
        st_413, _, _, _ = _request(
            self.port,
            "POST",
            "/api/auth/login",
            body=oversized,
            headers={"Origin": self.origin, "Content-Type": "application/json"},
        )
        self.assertEqual(st_413, 413)

        for i in range(10):
            st, _, _, _ = _request(
                self.port,
                "POST",
                "/api/auth/login",
                body={"username": "admin", "password": "wrong"},
                headers={"Origin": self.origin, "X-Real-IP": f"198.51.100.{i + 1}"},
            )
            self.assertEqual(st, 401)

        st_429, _, _, _ = _request(
            self.port,
            "POST",
            "/api/auth/login",
            body={"username": "admin", "password": "wrong"},
            headers={"Origin": self.origin, "X-Real-IP": "203.0.113.99"},
        )
        self.assertEqual(st_429, 429)


class TestUiTrustedProxy(unittest.TestCase):
    def test_trusted_proxy_secure_cookie_and_real_ip_rate_limit(self) -> None:
        port, cleanup = _start_test_server(
            {
                "HUB_AUTH_USER": "admin",
                "HUB_AUTH_PASS_HASH": _make_pbkdf2_hash("pass123456"),
                "HUB_TRUST_PROXY": "1",
                "HUB_COOKIE_SECURE": None,
            }
        )
        try:
            https_origin = f"https://127.0.0.1:{port}"
            st_ok, _, cookies, _ = _request(
                port,
                "POST",
                "/api/auth/login",
                body={"username": "admin", "password": "pass123456"},
                headers={
                    "Origin": https_origin,
                    "X-Forwarded-Proto": "https",
                    "X-Real-IP": "203.0.113.10",
                },
            )
            self.assertEqual(st_ok, 200)
            self.assertIn("Secure", cookies[0])
        finally:
            cleanup()


if __name__ == "__main__":
    unittest.main()
