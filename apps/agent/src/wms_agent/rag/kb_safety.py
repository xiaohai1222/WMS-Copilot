"""知识库文件边界安全校验（供管理后台列表/读写与离线入库共用，防路径穿越、符号链接与超大文件）。"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

# 严格单层安全文件名白名单
SAFE_KB_FILENAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5]+\.md$")
# 单篇知识库 Markdown 最大 2MB
MAX_KB_DOC_BYTES = 2 * 1024 * 1024
# Windows FILE_ATTRIBUTE_REPARSE_POINT 标志位（覆盖 symlink / junction）
_WIN_REPARSE_POINT_ATTR = 0x0400


class KbFileSecurityError(ValueError):
    """知识库文件安全策略拦截异常。"""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def is_symlink_or_reparse_point(path: Path) -> bool:
    """检查路径是否为符号链接或 Windows 重解析点（junction / symlink）。"""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs and (attrs & _WIN_REPARSE_POINT_ATTR):
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def resolve_safe_kb_path(base_dir: Path, filename: str, *, must_exist: bool = False) -> Path:
    """严格校验文件名、防路径穿越、拒绝符号链接，并在文件存在时校验大小 <= 2MB。"""
    if not filename or not SAFE_KB_FILENAME_RE.match(filename):
        raise KbFileSecurityError(
            code="INVALID_KB_FILENAME",
            message="非法知识库文件名，仅允许单层字母/数字/中文/下划线/连字符构成的 .md 文件。",
            status_code=400,
        )

    base_resolved = base_dir.resolve()
    candidate = base_resolved / filename

    # 先对未解引用的原始路径检查符号链接 / 重解析点
    if is_symlink_or_reparse_point(candidate):
        raise KbFileSecurityError(
            code="SYMLINK_NOT_ALLOWED",
            message="安全策略禁止读取或写入符号链接知识库文件。",
            status_code=400,
        )

    resolved = candidate.resolve()
    if resolved.parent != base_resolved or not resolved.is_relative_to(base_resolved):
        raise KbFileSecurityError(
            code="PATH_TRAVERSAL_BLOCKED",
            message="非法文件路径，已拦截越权访问。",
            status_code=400,
        )

    if resolved.exists():
        if not resolved.is_file():
            raise KbFileSecurityError(
                code="NOT_A_REGULAR_FILE",
                message="目标路径不是常规文件。",
                status_code=400,
            )
        st = os.lstat(candidate)
        if stat.S_ISLNK(st.st_mode):
            raise KbFileSecurityError(
                code="SYMLINK_NOT_ALLOWED",
                message="安全策略禁止访问符号链接知识库文件。",
                status_code=400,
            )
        if st.st_size > MAX_KB_DOC_BYTES:
            raise KbFileSecurityError(
                code="KB_FILE_TOO_LARGE",
                message=f"知识库文档大小超过限制（最大 {MAX_KB_DOC_BYTES // (1024 * 1024)}MB）。",
                status_code=413,
            )
    elif must_exist:
        raise KbFileSecurityError(
            code="KB_DOC_NOT_FOUND",
            message=f"知识库文档 [{filename}] 不存在。",
            status_code=404,
        )

    return candidate


def list_safe_kb_markdown_files(base_dir: Path) -> list[Path]:
    """安全遍历知识库目录下的常规 .md 文件，自动过滤符号链接、越界路径与超大文件。"""
    if not base_dir.is_dir():
        return []
    base_resolved = base_dir.resolve()
    safe_files: list[Path] = []
    for entry in sorted(base_resolved.iterdir(), key=lambda p: p.name):
        if not SAFE_KB_FILENAME_RE.match(entry.name):
            continue
        if is_symlink_or_reparse_point(entry):
            continue
        try:
            resolved = entry.resolve()
            if resolved.parent != base_resolved or not resolved.is_relative_to(base_resolved):
                continue
            st = os.lstat(entry)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_KB_DOC_BYTES:
                continue
        except OSError:
            continue
        safe_files.append(entry)
    return safe_files
