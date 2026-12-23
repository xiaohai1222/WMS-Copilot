#!/usr/bin/env python3
"""Controlled grant-lock and dual-condition maintenance engine for .agent-hub.
基于 HMAC 哈希链与仓外锚点防回滚的受控授权锁与双条件维护态引擎。
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_GRANT_TTL_SECONDS = 1800
MAX_GRANT_TTL_SECONDS = 7200
DEFAULT_MAINTENANCE_TTL_SECONDS = 900
MAX_MAINTENANCE_TTL_SECONDS = 1800
GENESIS_HASH = "0" * 64
STATE_VERSION = 1

_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_DRIVE_OR_UNC_RE = re.compile(r"^(?:[A-Za-z]:|\\\\|//)")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

PERMANENT_FORBIDDEN_PREFIXES = (".git", ".agent-hub/state")
PERMANENT_FORBIDDEN_EXACT = (
    ".agent-hub/local.override.json",
    ".agent-hub/local.override.json.lock",
)
PROTECTED_GOVERNANCE_PREFIXES = (".agent-hub", ".agents", ".cursor/rules")
PROTECTED_GOVERNANCE_EXACT = ("agents.md", "claude.md", "docs/agent_playbook.md")


class GrantError(Exception):
    """Structured error raised by GrantEngine with stable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


def _canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hmac_hex(key: bytes, text: str) -> str:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


def _fsync_file_obj(fh: Any) -> None:
    fh.flush()
    os.fsync(fh.fileno())


def _write_bytes_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            _fsync_file_obj(fh)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_bytes_atomic(path, raw)


def _get_long_path_name(path_str: str) -> str:
    if os.name != "nt":
        return path_str
    try:
        buf_len = 32768
        buf = ctypes.create_unicode_buffer(buf_len)
        res = ctypes.windll.kernel32.GetLongPathNameW(path_str, buf, buf_len)
        if 0 < res < buf_len:
            return buf.value
    except Exception:
        pass
    return path_str


def _is_reparse_point(path: Path) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return True
        except OSError:
            pass
    return False


def _match_prefix_or_exact(norm_lower: str, prefixes: tuple[str, ...], exacts: tuple[str, ...]) -> bool:
    if norm_lower in exacts:
        return True
    for pref in prefixes:
        if norm_lower == pref or norm_lower.startswith(pref + "/"):
            return True
    return False


def _is_permanent_forbidden(norm_lower: str) -> bool:
    if _match_prefix_or_exact(norm_lower, PERMANENT_FORBIDDEN_PREFIXES, PERMANENT_FORBIDDEN_EXACT):
        return True
    base = norm_lower.rsplit("/", 1)[-1]
    if base == ".env" or (base.startswith(".env.") and base != ".env.example"):
        return True
    return False


def _is_protected_governance(norm_lower: str) -> bool:
    return _match_prefix_or_exact(norm_lower, PROTECTED_GOVERNANCE_PREFIXES, PROTECTED_GOVERNANCE_EXACT)


def normalize_and_validate_repo_path(repo_root: Path, raw_path: str) -> str:
    """Validate and normalize a repo-relative path against Windows bypasses."""
    if not isinstance(raw_path, str):
        raise GrantError("INVALID_PATH", "路径必须是字符串")
    s = raw_path.strip() if False else raw_path
    if not s or any(ord(c) < 32 for c in s):
        raise GrantError("INVALID_PATH", f"非法空路径或控制字符: {raw_path!r}")
    if _DRIVE_OR_UNC_RE.match(s) or s.startswith("/") or s.startswith("\\"):
        raise GrantError("INVALID_PATH", f"禁止绝对路径、盘符或 UNC 路径: {raw_path!r}")
    if ":" in s or "*" in s or "?" in s:
        raise GrantError("INVALID_PATH", f"禁止 NTFS ADS 或通配符: {raw_path!r}")

    posix = s.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    parts = [p for p in posix.split("/") if p and p != "."]
    if not parts:
        raise GrantError("INVALID_PATH", f"路径不能为空或仅包含当前目录: {raw_path!r}")

    for seg in parts:
        if seg == "..":
            raise GrantError("INVALID_PATH", f"禁止上级目录穿越 '..': {raw_path!r}")
        if seg.endswith(" ") or seg.endswith("."):
            raise GrantError("INVALID_PATH", f"禁止路径段尾随空格或句点: {raw_path!r}")
        stem = seg.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            raise GrantError("INVALID_PATH", f"禁止 Windows 保留设备名: {raw_path!r}")

    repo_resolved = Path(os.path.realpath(_get_long_path_name(str(repo_root))))
    if _is_reparse_point(repo_root):
        raise GrantError("INVALID_PATH", "仓库根目录本身为重解析点/符号链接")

    cur = repo_root
    deepest_existing = repo_root
    remaining_parts: list[str] = []
    for idx, seg in enumerate(parts):
        cur = cur / seg
        if cur.exists() or os.path.islink(cur):
            if _is_reparse_point(cur):
                raise GrantError("INVALID_PATH", f"禁止符号链接或目录联接: {raw_path!r}")
            if cur.is_file():
                try:
                    if os.stat(cur).st_nlink > 1:
                        raise GrantError("INVALID_PATH", f"禁止 NTFS 硬链接文件: {raw_path!r}")
                except OSError as exc:
                    raise GrantError("INVALID_PATH", f"无法读取文件属性: {exc}") from exc
            deepest_existing = cur
        else:
            remaining_parts = parts[idx:]
            break

    long_existing = Path(os.path.realpath(_get_long_path_name(str(deepest_existing))))
    try:
        rel_existing = long_existing.relative_to(repo_resolved)
    except ValueError as exc:
        raise GrantError("INVALID_PATH", f"路径越界到仓库外: {raw_path!r}") from exc

    final_parts = [p for p in rel_existing.parts if p and p != "."] + remaining_parts
    if not final_parts:
        raise GrantError("INVALID_PATH", f"路径不能指向仓库根目录本身: {raw_path!r}")
    return "/".join(final_parts)


def compute_request_hash(
    *,
    scope: str,
    paths: list[str],
    commands: list[str] | None,
    ttl: int,
    conversation_id: str | None,
    maintenance_required: bool,
) -> str:
    payload = {
        "scope": scope,
        "paths": sorted(paths),
        "commands": sorted(commands or []),
        "ttl": int(ttl),
        "conversation_id": conversation_id or None,
        "maintenance_required": bool(maintenance_required),
    }
    return _sha256_text(_canonical_json(payload))


def _default_anchor_dir(repo_root: Path) -> Path:
    env_dir = os.environ.get("AGENT_HUB_ANCHOR_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    repo_key = str(Path(os.path.realpath(_get_long_path_name(str(repo_root))))).lower()
    repo_hash = hashlib.sha256(repo_key.encode("utf-8")).hexdigest()[:16]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else (Path.home() / ".agent-hub")
    return base / "agent-hub" / repo_hash


class GrantEngine:
    """Tamper-evident grant lock and dual-condition maintenance engine."""

    def __init__(
        self,
        repo_root: Path,
        *,
        anchor_dir: Path | None = None,
        local_override_path: Path | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.state_dir = self.repo_root / ".agent-hub" / "state"
        self.state_path = self.state_dir / "state.json"
        self.jsonl_path = self.state_dir / "grant_revocations.jsonl"
        self.lock_path = self.state_dir / ".state.lock"
        self.anchor_dir = Path(anchor_dir) if anchor_dir is not None else _default_anchor_dir(self.repo_root)
        self.key_path = self.anchor_dir / "hmac.key"
        self.anchor_path = self.anchor_dir / "anchor.json"
        self.local_override_path = (
            Path(local_override_path)
            if local_override_path is not None
            else (self.repo_root / ".agent-hub" / "local.override.json")
        )
        self._now = now_fn or time.time

    @contextmanager
    def _state_lock(self, timeout_seconds: float = 10.0) -> Iterator[None]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        deadline = time.monotonic() + timeout_seconds
        acquired = False
        try:
            while True:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise GrantError("STATE_LOCK_TIMEOUT", "获取状态写锁超时")
                    time.sleep(0.02)
            yield
        finally:
            if acquired:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()

    def _load_key(self) -> bytes:
        try:
            raw = self.key_path.read_bytes().strip()
            key = bytes.fromhex(raw.decode("ascii"))
            if len(key) != 32:
                raise ValueError("invalid key length")
            return key
        except Exception as exc:
            raise GrantError("HMAC_KEY_MISSING_OR_MISMATCH", f"HMAC 密钥缺失或损坏: {exc}") from exc

    def _ensure_key(self) -> bytes:
        if self.key_path.exists():
            return self._load_key()
        key = secrets.token_bytes(32)
        _write_bytes_atomic(self.key_path, (key.hex() + "\n").encode("ascii"))
        return key

    def _sign_state_dict(self, key: bytes, state: dict[str, Any]) -> dict[str, Any]:
        body = {
            "version": STATE_VERSION,
            "seq": state["seq"],
            "prev_hash": state["prev_hash"],
            "head_hash": state["head_hash"],
            "grants": state["grants"],
            "maintenance": state["maintenance"],
        }
        sig = _hmac_hex(key, _canonical_json(body))
        return {**body, "hmac": sig}

    def _verify_state_dict(self, key: bytes, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json 根对象非法")
        sig = raw.get("hmac")
        if not isinstance(sig, str) or not _HEX64_RE.match(sig):
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json 缺少合法 HMAC")
        body = {
            "version": raw.get("version"),
            "seq": raw.get("seq"),
            "prev_hash": raw.get("prev_hash"),
            "head_hash": raw.get("head_hash"),
            "grants": raw.get("grants"),
            "maintenance": raw.get("maintenance"),
        }
        expected = _hmac_hex(key, _canonical_json(body))
        if not hmac.compare_digest(sig, expected):
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json HMAC 校验失败")
        if not isinstance(body["seq"], int) or body["seq"] < 1:
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json seq 非法")
        if not isinstance(body["grants"], dict):
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json grants 非法")
        return body

    def _sign_anchor_dict(self, key: bytes, last_seq: int, head_hash: str) -> dict[str, Any]:
        body = {"version": STATE_VERSION, "last_seq": last_seq, "head_hash": head_hash}
        return {**body, "hmac": _hmac_hex(key, _canonical_json(body))}

    def _verify_anchor_dict(self, key: bytes, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise GrantError("STATE_INTEGRITY_ERROR", "anchor.json 根对象非法")
        sig = raw.get("hmac")
        if not isinstance(sig, str) or not _HEX64_RE.match(sig):
            raise GrantError("STATE_INTEGRITY_ERROR", "anchor.json 缺少合法 HMAC")
        body = {
            "version": raw.get("version"),
            "last_seq": raw.get("last_seq"),
            "head_hash": raw.get("head_hash"),
        }
        if not hmac.compare_digest(sig, _hmac_hex(key, _canonical_json(body))):
            raise GrantError("STATE_INTEGRITY_ERROR", "anchor.json HMAC 校验失败")
        if not isinstance(body["last_seq"], int) or body["last_seq"] < 1:
            raise GrantError("STATE_INTEGRITY_ERROR", "anchor.json last_seq 非法")
        return body

    def _parse_and_verify_jsonl(self, key: bytes) -> tuple[list[dict[str, Any]], list[bytes]]:
        if not self.jsonl_path.exists():
            return [], []
        raw_lines = self.jsonl_path.read_bytes().splitlines()
        entries: list[dict[str, Any]] = []
        prev = GENESIS_HASH
        for idx, raw_line in enumerate(raw_lines, start=1):
            if not raw_line.strip():
                raise GrantError("STATE_INTEGRITY_ERROR", f"grant_revocations.jsonl 第 {idx} 行为空行")
            try:
                obj = json.loads(raw_line.decode("utf-8"))
            except Exception as exc:
                raise GrantError("STATE_INTEGRITY_ERROR", f"grant_revocations.jsonl 第 {idx} 行 JSON 损坏") from exc
            if not isinstance(obj, dict):
                raise GrantError("STATE_INTEGRITY_ERROR", f"grant_revocations.jsonl 第 {idx} 行非对象")
            sig = obj.get("hmac")
            entry_hash = obj.get("entry_hash")
            if not isinstance(sig, str) or not isinstance(entry_hash, str):
                raise GrantError("STATE_INTEGRITY_ERROR", "jsonl 缺少签名或哈希")
            core = {
                "seq": obj.get("seq"),
                "ts": obj.get("ts"),
                "event": obj.get("event"),
                "grant_id": obj.get("grant_id"),
                "payload_hash": obj.get("payload_hash"),
                "prev_hash": obj.get("prev_hash"),
            }
            if core["seq"] != idx or core["prev_hash"] != prev:
                raise GrantError("STATE_INTEGRITY_ERROR", f"jsonl 第 {idx} 行序号或前驱哈希断链")
            if _sha256_text(_canonical_json(core)) != entry_hash:
                raise GrantError("STATE_INTEGRITY_ERROR", f"jsonl 第 {idx} 行 entry_hash 不匹配")
            expected_sig = _hmac_hex(key, _canonical_json({**core, "entry_hash": entry_hash}))
            if not hmac.compare_digest(sig, expected_sig):
                raise GrantError("STATE_INTEGRITY_ERROR", f"jsonl 第 {idx} 行 HMAC 校验失败")
            entries.append(obj)
            prev = entry_hash
        return entries, raw_lines

    def _load_and_verify(self, *, repair: bool = False) -> dict[str, Any]:
        has_key = self.key_path.exists()
        has_anchor = self.anchor_path.exists()
        has_state = self.state_path.exists()
        has_jsonl = self.jsonl_path.exists()

        if not has_key and not has_anchor and not has_state and not has_jsonl:
            return {
                "seq": 0,
                "prev_hash": GENESIS_HASH,
                "head_hash": GENESIS_HASH,
                "grants": {},
                "maintenance": None,
            }
        if not has_key:
            raise GrantError("HMAC_KEY_MISSING_OR_MISMATCH", "仓外 HMAC 密钥缺失但状态文件存在")
        if not has_anchor and not has_state and not has_jsonl:
            raise GrantError("STATE_WIPE_SUSPECTED", "HMAC 密钥存在但锚点与仓内状态全部缺失")

        key = self._load_key()
        entries, raw_lines = self._parse_and_verify_jsonl(key)

        if has_anchor and (not has_state or not has_jsonl):
            raise GrantError("STATE_ROLLBACK_OR_WIPE_DETECTED", "仓外锚点存在但仓内状态缺失")

        anchor: dict[str, Any] | None = None
        if has_anchor:
            try:
                anchor_raw = json.loads(self.anchor_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise GrantError("STATE_INTEGRITY_ERROR", "anchor.json 读取失败") from exc
            anchor = self._verify_anchor_dict(key, anchor_raw)

        # Case A: 首次提交步骤1后崩溃（只有 jsonl 第1行，无 state.json 与 anchor.json）
        if not has_state and not has_anchor and len(entries) == 1:
            if repair:
                _write_bytes_atomic(self.jsonl_path, b"")
            return {
                "seq": 0,
                "prev_hash": GENESIS_HASH,
                "head_hash": GENESIS_HASH,
                "grants": {},
                "maintenance": None,
            }
        if not has_state:
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json 缺失")

        try:
            state_raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise GrantError("STATE_INTEGRITY_ERROR", "state.json 读取失败") from exc
        state = self._verify_state_dict(key, state_raw)

        if not entries:
            raise GrantError("STATE_INTEGRITY_ERROR", "grant_revocations.jsonl 为空但 state.json 存在")

        last_entry = entries[-1]
        # 情况1：完全一致
        if last_entry["seq"] == state["seq"] and last_entry["entry_hash"] == state["head_hash"]:
            if anchor is None:
                # Case B 首次提交：seq==1 且 prev_hash==GENESIS_HASH
                if state["seq"] == 1 and state["prev_hash"] == GENESIS_HASH:
                    if repair:
                        _write_json_atomic(self.anchor_path, self._sign_anchor_dict(key, 1, state["head_hash"]))
                    return state
                raise GrantError("STATE_ROLLBACK_OR_WIPE_DETECTED", "anchor.json 缺失且非首次提交")
            if state["seq"] < anchor["last_seq"] or (
                state["seq"] == anchor["last_seq"] and state["head_hash"] != anchor["head_hash"]
            ):
                raise GrantError("STATE_ROLLBACK_OR_WIPE_DETECTED", "检测到状态回滚或哈希不一致")
            if state["seq"] == anchor["last_seq"] and state["head_hash"] == anchor["head_hash"]:
                return state
            if state["seq"] == anchor["last_seq"] + 1 and state["prev_hash"] == anchor["head_hash"]:
                # Case B：步骤2后崩溃，向前补齐 anchor
                if repair:
                    _write_json_atomic(
                        self.anchor_path, self._sign_anchor_dict(key, state["seq"], state["head_hash"])
                    )
                return state
            raise GrantError("STATE_ROLLBACK_OR_WIPE_DETECTED", "state 与 anchor 差距超过 1 步或断链")

        # 情况2：Case A（jsonl 比 state 多 1 条未提交尾行）
        if (
            len(entries) == state["seq"] + 1
            and last_entry["prev_hash"] == state["head_hash"]
            and anchor is not None
            and state["seq"] == anchor["last_seq"]
            and state["head_hash"] == anchor["head_hash"]
        ):
            if repair:
                kept = b"\n".join(raw_lines[:-1]) + (b"\n" if len(raw_lines) > 1 else b"")
                _write_bytes_atomic(self.jsonl_path, kept)
            return state

        raise GrantError("STATE_INTEGRITY_ERROR", "state.json 与 grant_revocations.jsonl 不一致")

    def _commit_transition(
        self,
        *,
        event: str,
        grant_id: str,
        new_grants: dict[str, Any],
        new_maintenance: dict[str, Any] | None,
        prev_state: dict[str, Any],
    ) -> dict[str, Any]:
        key = self._ensure_key()
        next_seq = prev_state["seq"] + 1
        prev_hash = prev_state["head_hash"]
        ts = float(self._now())
        payload_hash = _sha256_text(_canonical_json({"grants": new_grants, "maintenance": new_maintenance}))
        core = {
            "seq": next_seq,
            "ts": ts,
            "event": event,
            "grant_id": grant_id,
            "payload_hash": payload_hash,
            "prev_hash": prev_hash,
        }
        entry_hash = _sha256_text(_canonical_json(core))
        sig = _hmac_hex(key, _canonical_json({**core, "entry_hash": entry_hash}))
        entry = {**core, "entry_hash": entry_hash, "hmac": sig}

        # 1) 追加 jsonl + fsync
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.jsonl_path, "ab") as fh:
            fh.write((_canonical_json(entry) + "\n").encode("utf-8"))
            _fsync_file_obj(fh)

        # 2) 原子替换 state.json
        next_state = {
            "version": STATE_VERSION,
            "seq": next_seq,
            "prev_hash": prev_hash,
            "head_hash": entry_hash,
            "grants": new_grants,
            "maintenance": new_maintenance,
        }
        _write_json_atomic(self.state_path, self._sign_state_dict(key, next_state))

        # 3) 原子替换 anchor.json
        _write_json_atomic(self.anchor_path, self._sign_anchor_dict(key, next_seq, entry_hash))
        return next_state

    def _require_human_confirm(
        self, summary: dict[str, Any], interactive_confirm: Callable[[dict[str, Any]], bool] | None
    ) -> None:
        if interactive_confirm is not None:
            if not interactive_confirm(summary):
                raise GrantError("INTERACTIVE_APPROVAL_REQUIRED", "人工交互确认被拒绝")
            return
        if not sys.stdin.isatty():
            raise GrantError("INTERACTIVE_APPROVAL_REQUIRED", "必须通过真实交互式终端确认")
        code = str(summary.get("confirm_code", ""))
        print(f"\n[授权审批] 操作: {summary.get('action')} | 详情: {json.dumps(summary, ensure_ascii=False)}")
        entered = input(f"请输入确认码 '{code}' 以继续: ").strip()
        if not hmac.compare_digest(entered, code):
            raise GrantError("INTERACTIVE_APPROVAL_REQUIRED", "确认码不匹配，已拒绝")

    def _read_override_allowed(self) -> bool:
        try:
            if not self.local_override_path.exists():
                return False
            data = json.loads(self.local_override_path.read_text(encoding="utf-8"))
            return isinstance(data, dict) and data.get("maintenance_unlock_allowed") is True
        except Exception:
            return False

    def request_grant(
        self,
        *,
        scope: str,
        paths: list[str],
        commands: list[str] | None = None,
        ttl: int = DEFAULT_GRANT_TTL_SECONDS,
        conversation_id: str | None = None,
        maintenance_required: bool = False,
        reason: str = "",
        requested_by: str = "agent",
    ) -> dict[str, Any]:
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > MAX_GRANT_TTL_SECONDS:
            raise GrantError("INVALID_TTL", f"授权 TTL 必须在 1~{MAX_GRANT_TTL_SECONDS} 秒之间")
        if not paths:
            raise GrantError("INVALID_PATH", "paths 不能为空")

        norm_paths: list[str] = []
        needs_maint = False
        for raw_p in paths:
            norm = normalize_and_validate_repo_path(self.repo_root, raw_p)
            low = norm.lower()
            if _is_permanent_forbidden(low):
                raise GrantError("PERMANENTLY_FORBIDDEN_PATH", f"永久禁止路径不可申请授权: {norm}")
            if _is_protected_governance(low):
                needs_maint = True
            norm_paths.append(norm)

        if needs_maint and not maintenance_required:
            raise GrantError("MAINTENANCE_REQUIRED", "包含受保护治理路径，必须显式设置 maintenance_required=True")

        norm_cmds = sorted({c.strip() for c in (commands or []) if c and c.strip()})
        req_hash = compute_request_hash(
            scope=scope,
            paths=norm_paths,
            commands=norm_cmds,
            ttl=ttl,
            conversation_id=conversation_id,
            maintenance_required=maintenance_required,
        )
        grant_id = f"grt_{int(self._now())}_{secrets.token_hex(4)}"
        grant = {
            "grant_id": grant_id,
            "request_hash": req_hash,
            "status": "pending",
            "scope": scope,
            "allowed_paths": norm_paths,
            "allowed_commands": norm_cmds,
            "ttl": ttl,
            "conversation_id": conversation_id,
            "maintenance_required": bool(maintenance_required),
            "reason": reason,
            "requested_by": requested_by,
            "created_at": float(self._now()),
            "approved_at": None,
            "expires_at": None,
            "approved_by": None,
            "revoked_at": None,
        }
        with self._state_lock():
            state = self._load_and_verify(repair=True)
            grants = dict(state["grants"])
            grants[grant_id] = grant
            self._commit_transition(
                event="REQUEST",
                grant_id=grant_id,
                new_grants=grants,
                new_maintenance=state["maintenance"],
                prev_state=state,
            )
        return grant

    def approve_grant(
        self,
        *,
        grant_id: str,
        request_hash: str,
        approved_by: str = "human-tty",
        interactive_confirm: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        if not approved_by or approved_by.strip().lower() == "agent":
            raise GrantError("SELF_APPROVAL_FORBIDDEN", "禁止代理自批授权")

        with self._state_lock():
            state = self._load_and_verify(repair=True)
            grants = dict(state["grants"])
            if grant_id not in grants:
                raise GrantError("GRANT_NOT_FOUND", f"未找到授权单: {grant_id}")
            grant = dict(grants[grant_id])
            if grant.get("requested_by") == approved_by:
                raise GrantError("SELF_APPROVAL_FORBIDDEN", "申请者与审批者不能为同一主体")
            if grant.get("status") != "pending":
                raise GrantError("GRANT_NOT_PENDING", f"授权单当前状态不可批准: {grant.get('status')}")
            if not hmac.compare_digest(str(grant.get("request_hash", "")), request_hash):
                raise GrantError("REQUEST_HASH_MISMATCH", "request_hash 与申请内容不匹配")

            self._require_human_confirm(
                {
                    "action": "approve_grant",
                    "grant_id": grant_id,
                    "scope": grant["scope"],
                    "paths": grant["allowed_paths"],
                    "commands": grant.get("allowed_commands", []),
                    "conversation_id": grant.get("conversation_id"),
                    "maintenance_required": bool(grant.get("maintenance_required")),
                    "ttl": grant["ttl"],
                    "confirm_code": request_hash[:8],
                },
                interactive_confirm,
            )
            now = float(self._now())
            grant["status"] = "active"
            grant["approved_at"] = now
            grant["expires_at"] = now + int(grant["ttl"])
            grant["approved_by"] = approved_by
            grants[grant_id] = grant
            self._commit_transition(
                event="APPROVE",
                grant_id=grant_id,
                new_grants=grants,
                new_maintenance=state["maintenance"],
                prev_state=state,
            )
            return grant

    def revoke_grant(
        self,
        *,
        grant_id: str | None = None,
        revoke_all: bool = False,
        reason: str = "",
        revoked_by: str = "user",
    ) -> dict[str, Any]:
        with self._state_lock():
            state = self._load_and_verify(repair=True)
            grants = dict(state["grants"])
            now = float(self._now())
            revoked_ids: list[str] = []
            if revoke_all:
                for gid, g in list(grants.items()):
                    if g.get("status") in ("pending", "active"):
                        g2 = dict(g)
                        g2["status"] = "revoked"
                        g2["revoked_at"] = now
                        g2["revoke_reason"] = reason
                        g2["revoked_by"] = revoked_by
                        grants[gid] = g2
                        revoked_ids.append(gid)
                target_id = "ALL"
            else:
                if not grant_id or grant_id not in grants:
                    raise GrantError("GRANT_NOT_FOUND", f"未找到授权单: {grant_id}")
                g2 = dict(grants[grant_id])
                g2["status"] = "revoked"
                g2["revoked_at"] = now
                g2["revoke_reason"] = reason
                g2["revoked_by"] = revoked_by
                grants[grant_id] = g2
                revoked_ids.append(grant_id)
                target_id = grant_id

            self._commit_transition(
                event="REVOKE",
                grant_id=target_id,
                new_grants=grants,
                new_maintenance=state["maintenance"],
                prev_state=state,
            )
            return {"revoked_ids": revoked_ids, "count": len(revoked_ids)}

    def enable_maintenance(
        self,
        *,
        reason: str,
        ttl: int = DEFAULT_MAINTENANCE_TTL_SECONDS,
        approved_by: str = "human-tty",
        interactive_confirm: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        if not self._read_override_allowed():
            raise GrantError("MAINTENANCE_OVERRIDE_DISABLED", "local.override.json 未开启 maintenance_unlock_allowed")
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > MAX_MAINTENANCE_TTL_SECONDS:
            raise GrantError("INVALID_TTL", f"维护态 TTL 必须在 1~{MAX_MAINTENANCE_TTL_SECONDS} 秒之间")
        if not approved_by or approved_by.strip().lower() == "agent":
            raise GrantError("SELF_APPROVAL_FORBIDDEN", "禁止代理自行开启维护态")

        with self._state_lock():
            state = self._load_and_verify(repair=True)
            self._require_human_confirm(
                {
                    "action": "enable_maintenance",
                    "reason": reason,
                    "ttl": ttl,
                    "confirm_code": "MAINT-ON",
                },
                interactive_confirm,
            )
            now = float(self._now())
            maint = {
                "enabled_at": now,
                "expires_at": now + ttl,
                "ttl": ttl,
                "reason": reason,
                "approved_by": approved_by,
            }
            self._commit_transition(
                event="MAINT_ENABLE",
                grant_id="MAINTENANCE",
                new_grants=state["grants"],
                new_maintenance=maint,
                prev_state=state,
            )
            return maint

    def disable_maintenance(self, *, reason: str = "", disabled_by: str = "user") -> dict[str, Any]:
        with self._state_lock():
            state = self._load_and_verify(repair=True)
            self._commit_transition(
                event="MAINT_DISABLE",
                grant_id="MAINTENANCE",
                new_grants=state["grants"],
                new_maintenance=None,
                prev_state=state,
            )
            return {"active": False, "reason": reason, "disabled_by": disabled_by}

    def maintenance_status(self) -> dict[str, Any]:
        override_allowed = self._read_override_allowed()
        try:
            state = self._load_and_verify(repair=False)
        except GrantError as exc:
            return {
                "override_allowed": override_allowed,
                "ticket_active": False,
                "active": False,
                "remaining_seconds": 0,
                "integrity": {"ok": False, "code": exc.code, "message": exc.message},
            }
        maint = state.get("maintenance")
        now = float(self._now())
        ticket_active = bool(isinstance(maint, dict) and float(maint.get("expires_at", 0)) > now)
        remaining = max(0, int(float(maint["expires_at"]) - now)) if ticket_active and maint else 0
        return {
            "override_allowed": override_allowed,
            "ticket_active": ticket_active,
            "active": bool(override_allowed and ticket_active),
            "remaining_seconds": remaining,
            "integrity": {"ok": True, "code": "OK"},
        }

    def check_access(
        self,
        *,
        action: str,
        paths: list[str] | None = None,
        command_category: str | None = None,
        scope: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        # 统一鉴权入口：校验动作/路径合法性、永久禁区、治理路径双条件维护态，并按优先级返回最准确的拒绝原因。
        write_actions = {"write", "edit", "write_file", "edit_file"}
        if action not in write_actions and action != "run_command":
            return {"allowed": False, "code": "INVALID_ACTION", "message": f"未知或不支持的动作类型: {action}"}
        if action in write_actions and not paths:
            return {"allowed": False, "code": "INVALID_PATH", "message": "写操作必须指定目标路径"}

        norm_paths: list[str] = []
        needs_maint = False
        for raw_p in paths or []:
            try:
                norm = normalize_and_validate_repo_path(self.repo_root, raw_p)
            except GrantError as exc:
                return {"allowed": False, "code": exc.code, "message": exc.message}
            low = norm.lower()
            if _is_permanent_forbidden(low):
                return {"allowed": False, "code": "PERMANENTLY_FORBIDDEN_PATH", "message": f"永久禁止路径: {norm}"}
            if _is_protected_governance(low):
                needs_maint = True
            norm_paths.append(norm)

        try:
            state = self._load_and_verify(repair=False)
        except GrantError as exc:
            return {"allowed": False, "code": exc.code, "message": exc.message}

        if needs_maint:
            maint = state.get("maintenance")
            now = float(self._now())
            if not (
                self._read_override_allowed()
                and isinstance(maint, dict)
                and float(maint.get("expires_at", 0)) > now
            ):
                return {"allowed": False, "code": "MAINTENANCE_REQUIRED", "message": "受保护路径需要有效双条件维护态"}

        now = float(self._now())
        grants = list(state.get("grants", {}).values())
        denial_priority = {
            "NO_ACTIVE_GRANT": 0,
            "GRANT_REVOKED": 1,
            "GRANT_EXPIRED": 2,
            "CONVERSATION_MISMATCH": 3,
            "SCOPE_MISMATCH": 4,
            "MAINTENANCE_REQUIRED": 5,
            "PATH_OUT_OF_SCOPE": 6,
            "COMMAND_NOT_ALLOWED": 7,
        }
        best_denial = ("NO_ACTIVE_GRANT", "没有有效授权票据")

        def _set_denial(code: str, msg: str) -> None:
            nonlocal best_denial
            if denial_priority.get(code, 0) >= denial_priority.get(best_denial[0], 0):
                best_denial = (code, msg)

        for g in grants:
            status = g.get("status")
            if status == "revoked":
                _set_denial("GRANT_REVOKED", "授权已吊销")
                continue
            if status != "active":
                continue
            if float(g.get("expires_at", 0)) <= now:
                _set_denial("GRANT_EXPIRED", "授权已过期")
                continue
            if g.get("conversation_id") and g.get("conversation_id") != conversation_id:
                _set_denial("CONVERSATION_MISMATCH", "会话 ID 不匹配")
                continue
            if scope and g.get("scope") != scope:
                _set_denial("SCOPE_MISMATCH", "授权 scope 不匹配")
                continue
            if g.get("maintenance_required"):
                maint_check = state.get("maintenance")
                if not (
                    self._read_override_allowed()
                    and isinstance(maint_check, dict)
                    and float(maint_check.get("expires_at", 0)) > now
                ):
                    _set_denial("MAINTENANCE_REQUIRED", "票据声明需要双条件维护态，但当前维护态未开启或已过期")
                    continue

            allowed_lows = [p.lower() for p in g.get("allowed_paths", [])]
            if norm_paths:
                all_covered = all(
                    any(np.lower() == ap or np.lower().startswith(ap + "/") for ap in allowed_lows)
                    for np in norm_paths
                )
                if not all_covered:
                    _set_denial("PATH_OUT_OF_SCOPE", "目标路径超出授权白名单")
                    continue

            if action == "run_command":
                allowed_cmds = set(g.get("allowed_commands", []))
                if not command_category or command_category not in allowed_cmds:
                    _set_denial("COMMAND_NOT_ALLOWED", f"命令类别未授权: {command_category}")
                    continue

            return {"allowed": True, "code": "ALLOW", "grant_id": g["grant_id"]}

        return {"allowed": False, "code": best_denial[0], "message": best_denial[1]}

    def get_status(self) -> dict[str, Any]:
        try:
            state = self._load_and_verify(repair=False)
            integrity = {"ok": True, "code": "OK"}
        except GrantError as exc:
            return {
                "integrity": {"ok": False, "code": exc.code, "message": exc.message},
                "seq": 0,
                "active_grants": [],
                "pending_grants": [],
                "maintenance": self.maintenance_status(),
            }
        now = float(self._now())
        active = [
            g for g in state["grants"].values() if g.get("status") == "active" and float(g.get("expires_at", 0)) > now
        ]
        pending = [g for g in state["grants"].values() if g.get("status") == "pending"]
        return {
            "integrity": integrity,
            "seq": state["seq"],
            "active_grants": active,
            "pending_grants": pending,
            "maintenance": self.maintenance_status(),
        }

    def reset_state(
        self,
        *,
        reason: str = "manual-reset",
        interactive_confirm: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        self._require_human_confirm(
            {"action": "reset_state", "reason": reason, "confirm_code": "RESET-STATE"},
            interactive_confirm,
        )
        with self._state_lock():
            for p in (self.state_path, self.jsonl_path, self.anchor_path):
                if p.exists():
                    p.unlink()
            self._commit_transition(
                event="RESET",
                grant_id="SYSTEM",
                new_grants={},
                new_maintenance=None,
                prev_state={
                    "seq": 0,
                    "prev_hash": GENESIS_HASH,
                    "head_hash": GENESIS_HASH,
                    "grants": {},
                    "maintenance": None,
                },
            )
        return {"reset": True, "reason": reason}
