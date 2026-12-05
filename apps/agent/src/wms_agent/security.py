"""零重依赖密码哈希（hashlib.scrypt）与 HMAC-SHA256 JWT 签发/验签模块（含生产强密钥门控与 token_version）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

from wms_agent.config import settings

logger = logging.getLogger("wms_agent.security")

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16

# 防止被篡改的存量哈希触发内存/CPU 拒绝服务
_MAX_SCRYPT_N = 65536
_MAX_SCRYPT_R = 16
_MAX_SCRYPT_P = 4
_MAX_DKLEN = 64

_MIN_PROD_JWT_SECRET_LEN = 32
_WEAK_SECRET_MARKERS = ("changeme", "placeholder", "change-in-prod", "default-secret")

_DEV_JWT_WARNED = False


def validate_password_strength(password: str) -> str:
    """校验密码基础底线：6-128 位非空白字符，且不能为纯数字。"""
    if not isinstance(password, str) or not (6 <= len(password) <= 128) or any(ch.isspace() for ch in password):
        raise ValueError("密码需至少 6 位且不能包含空格")
    if password.isdigit():
        raise ValueError("密码不能为纯数字")
    return password


def hash_password(password: str) -> str:
    """使用 Python 标准库 hashlib.scrypt + 随机盐生成密码摘要。"""
    if not password:
        raise ValueError("密码不能为空")
    salt = os.urandom(_SCRYPT_SALT_BYTES)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """使用常量时间比对校验明文密码与 scrypt 存储哈希（限制参数上界防 DoS）。"""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        if not (1024 <= n <= _MAX_SCRYPT_N and (n & (n - 1)) == 0):
            return False
        if not (1 <= r <= _MAX_SCRYPT_R and 1 <= p <= _MAX_SCRYPT_P):
            return False
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
        if not (8 <= len(salt) <= 64 and 16 <= len(expected) <= _MAX_DKLEN):
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def is_production_mode() -> bool:
    return (settings.env_mode or "").strip().lower() in {"production", "prod"}


def validate_security_configuration() -> None:
    """生产环境启动安全门控：强制要求显式配置强随机 JWT_SECRET（长度 >= 32）。"""
    if not is_production_mode():
        return
    configured = (settings.jwt_secret or "").strip()
    if len(configured) < _MIN_PROD_JWT_SECRET_LEN:
        raise RuntimeError(
            f"生产模式 (ENV_MODE={settings.env_mode}) 启动被拒：必须在环境变量中显式配置长度 >= {_MIN_PROD_JWT_SECRET_LEN} 的强随机 JWT_SECRET。"
        )
    lower = configured.lower()
    if any(marker in lower for marker in _WEAK_SECRET_MARKERS):
        raise RuntimeError(
            "生产模式启动被拒：JWT_SECRET 包含占位符关键字，请替换为强随机密钥。"
        )


def get_jwt_signing_key() -> bytes:
    """获取 JWT HMAC-SHA256 签名密钥；production 模式强制要求强 JWT_SECRET。"""
    global _DEV_JWT_WARNED
    validate_security_configuration()
    configured = (settings.jwt_secret or "").strip()
    if configured:
        return configured.encode("utf-8")
    if not _DEV_JWT_WARNED:
        _DEV_JWT_WARNED = True
        logger.warning(
            "未配置 JWT_SECRET，当前仅在开发模式使用派生稳定密钥；生产部署请设置 ENV_MODE=production 与长度 >= 32 的强随机 JWT_SECRET。"
        )
    seed = f"wms-copilot-local-dev-jwt-key::{settings.database_url}"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def create_access_token(
    *,
    user_id: int,
    username: str,
    role: str,
    token_version: int = 1,
    expire_hours: int | None = None,
) -> str:
    """签发标准三段式 HS256 JWT（内嵌 token_version 字段 tv 支持即时撤销）。"""
    now = int(time.time())
    ttl_hours = settings.jwt_expire_hours if expire_hours is None else expire_hours
    exp = now + max(1, int(ttl_hours)) * 3600

    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "tv": int(token_version),
        "iat": now,
        "exp": exp,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(get_jwt_signing_key(), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def decode_access_token(token: str) -> dict[str, Any] | None:
    """验签并解析 HS256 JWT；签名无效、格式错误或已过期时返回 None。"""
    if not token or not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            return None
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(get_jwt_signing_key(), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)) or int(exp) <= int(time.time()):
            return None
        return payload
    except Exception:
        return None
