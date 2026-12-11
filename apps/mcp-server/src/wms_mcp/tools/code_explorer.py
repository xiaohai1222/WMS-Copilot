"""工作区脱敏代码沙箱检索、切片读取与静态索引工具（Code Explorer MCP）。"""

from __future__ import annotations

import fnmatch
import json
import ntpath
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from typing import Any

import anyio

from wms_mcp.db import db

DEFAULT_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".svn",
        ".idea",
        ".vscode",
        "node_modules",
        "target",
        "build",
        "dist",
        "vendor",
        "runtime",
        "logs",
        "__pycache__",
        ".venv",
    }
)
DEFAULT_IGNORE_FILE_GLOBS = (
    "*.min.js",
    "*.map",
    "*.jar",
    "*.class",
    "*.lock",
)
SENSITIVE_FILE_GLOBS = (
    ".env",
    ".env.*",
    "application*.yml",
    "application*.yaml",
    "application*.properties",
    "database.php",
    "*.pem",
    "*.key",
    "*secret*",
    "*credential*",
    "*password*",
)

MAX_FILE_SIZE_BYTES = 512 * 1024
SEARCH_TIMEOUT_SECONDS = 5.0
MAX_SEARCH_RESULTS = 30
MAX_PREVIEW_CHARS = 180
MAX_SLICE_LINES = 80
MAX_SLICE_CHARS = 4000
MAX_INDEX_ENTRY_POINTS = 40
MAX_INDEX_TABLE_REFS = 40

LANGUAGE_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".java": "java",
    ".kt": "kotlin",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".php": "php",
    ".sql": "sql",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".xml": "xml",
    ".md": "markdown",
    ".sh": "shell",
    ".ps1": "powershell",
    ".properties": "properties",
    ".html": "html",
    ".css": "css",
    ".scss": "scss",
}

ENTRY_POINT_PATTERNS = (
    re.compile(
        r"@(?:Request|Get|Post|Put|Delete|Patch)Mapping\s*(?:\([^)]*\))?",
    ),
    re.compile(
        r"@(?:app|router|bp)\.(?:get|post|put|delete|patch|route)\s*\([^)]*\)",
    ),
    re.compile(
        r"\b(?:app|router)\.(?:get|post|put|delete|patch)\s*\(\s*['\"][^'\"]+['\"]",
    ),
)

SQL_TABLE_PATTERN = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TRUNCATE\s+TABLE|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|ALTER\s+TABLE)\s+"
    r"([`\"']?[a-zA-Z_][a-zA-Z0-9_.]*[`\"']?)",
    re.IGNORECASE,
)
ORM_TABLE_PATTERN = re.compile(
    r"(?:@Table\s*\(\s*name\s*=|__tablename__\s*=)\s*[\"']([a-zA-Z_][a-zA-Z0-9_.]*)[\"']",
    re.IGNORECASE,
)
PYTHON_FROM_IMPORT_RE = re.compile(r"^\s*from\s+[a-zA-Z0-9_.]+\s+import\b")
SQL_TABLE_STOPWORDS = frozenset(
    {
        "select",
        "where",
        "set",
        "values",
        "dual",
        "lateral",
        "unnest",
        "null",
        "true",
        "false",
        "table",
        "index",
        "view",
        "if",
        "not",
        "exists",
        "only",
        "the",
        "this",
        "that",
        "which",
        "which_one",
        "current",
    }
)


def _parse_ignore_patterns(raw: Any) -> list[str]:
    """解析仓库配置的 ignore_patterns 字段为规范化模式列表。"""
    if raw is None:
        return []
    items: list[Any]
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                items = parsed if isinstance(parsed, list) else [stripped]
            except json.JSONDecodeError:
                items = [part for part in stripped.split(",")]
        else:
            items = [part for part in stripped.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []

    patterns: list[str] = []
    for item in items:
        pat = str(item).strip().replace("\\", "/").strip("/")
        if pat:
            patterns.append(pat)
    return patterns


def _is_sensitive_rel_path(rel_path: str) -> bool:
    """判断相对路径是否命中敏感文件黑名单（按路径各段与文件名逐一校验）。"""
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = [p.lower() for p in PurePosixPath(norm).parts if p not in ("", ".")]
    norm_lower = norm.lower()
    for pat in SENSITIVE_FILE_GLOBS:
        pat_lower = pat.lower()
        if fnmatch.fnmatchcase(norm_lower, pat_lower):
            return True
        if any(fnmatch.fnmatchcase(part, pat_lower) for part in parts):
            return True
    return False


def _is_ignored_rel_path(
    rel_path: str,
    extra_patterns: list[str],
    *,
    is_dir: bool = False,
) -> bool:
    """判断相对路径是否属于默认忽略项或仓库自定义 ignore_patterns。"""
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = [p for p in PurePosixPath(norm).parts if p not in ("", ".")]
    parts_lower = [p.lower() for p in parts]

    for part in parts:
        if part in DEFAULT_IGNORE_DIRS:
            return True

    if not is_dir and parts_lower:
        filename_lower = parts_lower[-1]
        for glob_pat in DEFAULT_IGNORE_FILE_GLOBS:
            if fnmatch.fnmatchcase(filename_lower, glob_pat):
                return True

    norm_lower = norm.lower()
    for raw_pat in extra_patterns:
        pat = raw_pat.lower().removesuffix("/**")
        if not pat:
            continue
        if (
            fnmatch.fnmatchcase(norm_lower, pat)
            or fnmatch.fnmatchcase(norm_lower, f"{pat}/*")
            or any(fnmatch.fnmatchcase(part, pat) for part in parts_lower)
        ):
            return True

    return False


def _is_binary_file(file_path: Path) -> bool:
    """通过读取文件头部字节是否包含 NUL 字节判断是否为二进制文件。"""
    try:
        with file_path.open("rb") as f:
            chunk = f.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


def _truncate_preview(line: str, limit: int = MAX_PREVIEW_CHARS) -> str:
    """规范化代码行预览并限制在 limit 字符以内。"""
    cleaned = line.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _resolve_sandbox_target(root_path: str, rel_path: str) -> tuple[Path | None, str, dict[str, Any] | None]:
    """校验沙箱根路径与目标相对路径安全性，拦截越权与敏感文件。"""
    root = Path(root_path)
    if not root.is_dir():
        return None, "", {
            "ok": False,
            "error_code": "INVALID_REPO_ROOT",
            "message": "仓库 root_path 不是有效的本机目录",
        }

    if not isinstance(rel_path, str) or not rel_path.strip() or "\x00" in rel_path:
        return None, "", {
            "ok": False,
            "error_code": "PATH_OUT_OF_SANDBOX",
            "message": "非法文件路径或包含空字符",
        }

    raw_rel = rel_path.strip()
    if (
        raw_rel.startswith(("/", "\\"))
        or ntpath.splitdrive(raw_rel)[0] != ""
        or Path(raw_rel).is_absolute()
        or PureWindowsPath(raw_rel).is_absolute()
    ):
        return None, "", {
            "ok": False,
            "error_code": "PATH_OUT_OF_SANDBOX",
            "message": "禁止使用绝对路径访问沙箱外文件",
        }

    posix_rel = raw_rel.replace("\\", "/")
    posix_parts = PurePosixPath(posix_rel).parts
    if ".." in posix_parts:
        return None, "", {
            "ok": False,
            "error_code": "PATH_OUT_OF_SANDBOX",
            "message": "文件路径禁止包含越权上级目录跳转",
        }

    resolved_root = root.resolve()
    try:
        resolved_target = (resolved_root / raw_rel).resolve()
    except OSError:
        return None, "", {
            "ok": False,
            "error_code": "PATH_OUT_OF_SANDBOX",
            "message": "无法解析目标路径",
        }

    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        return None, "", {
            "ok": False,
            "error_code": "PATH_OUT_OF_SANDBOX",
            "message": "文件路径超出仓库沙箱范围",
        }

    normalized_rel = resolved_target.relative_to(resolved_root).as_posix()
    if _is_sensitive_rel_path(posix_rel) or _is_sensitive_rel_path(normalized_rel):
        return None, normalized_rel, {
            "ok": False,
            "error_code": "SENSITIVE_FILE_BLOCKED",
            "message": "安全策略禁止读取敏感配置文件或密钥文件",
        }

    return resolved_target, normalized_rel, None


def _build_rg_exclude_globs(extra_patterns: list[str]) -> list[str]:
    """构造 ripgrep 排除 glob 参数。"""
    globs: list[str] = []
    for d in sorted(DEFAULT_IGNORE_DIRS):
        globs.extend(["--glob", f"!{d}/**", "--glob", f"!**/{d}/**"])
    for pat in DEFAULT_IGNORE_FILE_GLOBS:
        globs.extend(["--glob", f"!{pat}", "--glob", f"!**/{pat}"])
    for pat in SENSITIVE_FILE_GLOBS:
        globs.extend(["--glob", f"!{pat}", "--glob", f"!**/{pat}"])
    for pat in extra_patterns:
        cleaned = pat.removesuffix("/**")
        if cleaned:
            globs.extend(["--glob", f"!{cleaned}", "--glob", f"!{cleaned}/**", "--glob", f"!**/{cleaned}"])
    return globs


def _search_repo_with_rg(
    rg_bin: str,
    repo: dict[str, Any],
    root: Path,
    query: str,
    extra_patterns: list[str],
    remaining_limit: int,
    timeout_sec: float,
) -> tuple[list[dict[str, Any]], bool]:
    """使用 rg 在单个仓库中检索（5 秒超时保护）。"""
    cmd = [
        rg_bin,
        "--line-number",
        "--no-heading",
        "--color",
        "never",
        "--fixed-strings",
        "--ignore-case",
        "--no-ignore",
        "--hidden",
        "--max-filesize",
        "512K",
        *_build_rg_exclude_globs(extra_patterns),
        "--",
        query,
        ".",
    ]
    matches: list[dict[str, Any]] = []
    truncated = False
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, timeout_sec),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return [], True

    if proc.returncode not in (0, 1):
        return [], False

    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split(":", 2)
        if len(parts) < 3:
            continue
        raw_path, raw_line_no, raw_text = parts
        rel_path = raw_path.replace("\\", "/")
        while rel_path.startswith("./"):
            rel_path = rel_path[2:]
        if _is_sensitive_rel_path(rel_path) or _is_ignored_rel_path(rel_path, extra_patterns):
            continue
        try:
            line_no = int(raw_line_no)
        except ValueError:
            continue
        if len(matches) >= remaining_limit:
            truncated = True
            break
        matches.append(
            {
                "repo_id": repo["id"],
                "repo_name": repo["name"],
                "rel_path": rel_path,
                "line_no": line_no,
                "preview": _truncate_preview(raw_text),
            }
        )

    return matches, truncated


def _search_repo_python(
    repo: dict[str, Any],
    root: Path,
    query: str,
    extra_patterns: list[str],
    remaining_limit: int,
    deadline: float,
) -> tuple[list[dict[str, Any]], bool]:
    """无 rg 时降级使用 Python 遍历单个仓库（5 秒超时，跳过 >512KB 与二进制文件）。"""
    query_lower = query.lower()
    matches: list[dict[str, Any]] = []
    truncated = False
    resolved_root = root.resolve()

    for dirpath, dirnames, filenames in os.walk(resolved_root):
        if monotonic() >= deadline:
            truncated = True
            break

        current_dir = Path(dirpath)
        rel_dir = "" if current_dir == resolved_root else current_dir.relative_to(resolved_root).as_posix()

        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            candidate_rel = f"{rel_dir}/{dname}" if rel_dir else dname
            if _is_sensitive_rel_path(candidate_rel) or _is_ignored_rel_path(
                candidate_rel, extra_patterns, is_dir=True
            ):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if monotonic() >= deadline:
                truncated = True
                break

            rel_file = f"{rel_dir}/{fname}" if rel_dir else fname
            if _is_sensitive_rel_path(rel_file) or _is_ignored_rel_path(
                rel_file, extra_patterns, is_dir=False
            ):
                continue

            file_path = current_dir / fname
            try:
                if file_path.stat().st_size > MAX_FILE_SIZE_BYTES:
                    continue
            except OSError:
                continue

            if _is_binary_file(file_path):
                continue

            try:
                with file_path.open("r", encoding="utf-8", errors="replace") as f:
                    for line_no, line in enumerate(f, start=1):
                        if query_lower in line.lower():
                            if len(matches) >= remaining_limit:
                                return matches, True
                            matches.append(
                                {
                                    "repo_id": repo["id"],
                                    "repo_name": repo["name"],
                                    "rel_path": rel_file,
                                    "line_no": line_no,
                                    "preview": _truncate_preview(line),
                                }
                            )
            except OSError:
                continue

        if truncated:
            break

    return matches, truncated


def _search_sync(
    repos: list[dict[str, Any]],
    query: str,
    max_results: int,
) -> tuple[list[dict[str, Any]], bool, str]:
    """同步执行多仓库检索（优先 rg，缺失时统一降级 Python 遍历）。"""
    rg_bin = shutil.which("rg")
    engine = "rg" if rg_bin else "python"
    deadline = monotonic() + SEARCH_TIMEOUT_SECONDS
    all_matches: list[dict[str, Any]] = []
    truncated = False

    for repo in repos:
        remaining_time = deadline - monotonic()
        if remaining_time <= 0:
            truncated = True
            break

        root = Path(str(repo.get("root_path", "")))
        if not root.is_dir():
            continue

        extra_patterns = _parse_ignore_patterns(repo.get("ignore_patterns"))
        remaining_limit = max_results - len(all_matches)
        if remaining_limit <= 0:
            truncated = True
            break

        if rg_bin:
            repo_matches, repo_truncated = _search_repo_with_rg(
                rg_bin, repo, root, query, extra_patterns, remaining_limit, remaining_time
            )
        else:
            repo_matches, repo_truncated = _search_repo_python(
                repo, root, query, extra_patterns, remaining_limit, deadline
            )

        all_matches.extend(repo_matches)
        if repo_truncated:
            truncated = True
        if len(all_matches) >= max_results and repo_truncated:
            break

    return all_matches[:max_results], truncated, engine


async def search_code_symbol(
    workspace_id: int,
    query: str,
    repo_id: int | None = None,
    max_results: int = 15,
) -> dict[str, Any]:
    """在工作区已启用的代码仓库中检索符号或关键字，严格过滤敏感文件与忽略目录。"""
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        return {
            "ok": False,
            "error_code": "INVALID_QUERY",
            "message": "query 不能为空",
            "query": "",
            "matches": [],
            "truncated": False,
            "engine": "none",
        }

    clamped_max = max(1, min(MAX_SEARCH_RESULTS, int(max_results)))

    if repo_id is not None:
        repos = await db.fetch_all(
            "SELECT id, workspace_id, name, root_path, ignore_patterns, is_active "
            "FROM workspace_repos WHERE workspace_id = %s AND id = %s AND is_active = TRUE",
            (workspace_id, repo_id),
        )
        if not repos:
            return {
                "ok": False,
                "error_code": "REPO_UNAVAILABLE",
                "message": "代码仓库不存在、未启用或不属于当前工作区",
                "query": cleaned_query,
                "matches": [],
                "truncated": False,
                "engine": "none",
            }
    else:
        repos = await db.fetch_all(
            "SELECT id, workspace_id, name, root_path, ignore_patterns, is_active "
            "FROM workspace_repos WHERE workspace_id = %s AND is_active = TRUE ORDER BY id ASC",
            (workspace_id,),
        )

    matches, truncated, engine = await anyio.to_thread.run_sync(
        _search_sync, repos, cleaned_query, clamped_max
    )
    return {
        "ok": True,
        "query": cleaned_query,
        "matches": matches,
        "truncated": truncated,
        "engine": engine,
    }


def _read_slice_sync(
    target_path: Path,
    start_line: int,
    end_line: int,
) -> tuple[int, int, bool, str] | dict[str, Any]:
    """同步读取指定行范围切片并执行 80 行与 4000 字符双截断。"""
    try:
        if target_path.stat().st_size > MAX_FILE_SIZE_BYTES:
            return {
                "ok": False,
                "error_code": "FILE_TOO_LARGE",
                "message": "文件超过 512KB 读取限制",
            }
    except OSError:
        return {
            "ok": False,
            "error_code": "FILE_NOT_FOUND",
            "message": "无法访问目标文件",
        }

    if _is_binary_file(target_path):
        return {
            "ok": False,
            "error_code": "BINARY_FILE_UNSUPPORTED",
            "message": "不支持读取二进制文件",
        }

    text = target_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total_lines = len(lines)

    if total_lines == 0 or start_line > total_lines:
        return total_lines, min(end_line, total_lines), False, ""

    truncated = False
    clamped_end = min(end_line, start_line + MAX_SLICE_LINES - 1)
    if end_line > clamped_end:
        truncated = True
    actual_end = min(clamped_end, total_lines)

    formatted_lines: list[str] = []
    current_len = 0
    last_included_line = start_line - 1

    for line_no in range(start_line, actual_end + 1):
        formatted = f"{line_no}: {lines[line_no - 1]}"
        separator_len = 1 if formatted_lines else 0
        if current_len + separator_len + len(formatted) > MAX_SLICE_CHARS:
            if not formatted_lines:
                formatted_lines.append(formatted[: MAX_SLICE_CHARS - 3] + "...")
                last_included_line = line_no
            truncated = True
            break
        formatted_lines.append(formatted)
        current_len += separator_len + len(formatted)
        last_included_line = line_no

    content = "\n".join(formatted_lines)
    return total_lines, last_included_line, truncated, content


async def read_code_slice(
    workspace_id: int,
    repo_id: int,
    rel_path: str,
    start_line: int,
    end_line: int,
) -> dict[str, Any]:
    """在沙箱边界内读取指定代码文件的行切片，严格拦截越权与敏感文件。"""
    if start_line < 1 or end_line < start_line:
        return {
            "ok": False,
            "error_code": "INVALID_LINE_RANGE",
            "message": "行号范围无效：需满足 1 <= start_line <= end_line",
        }

    repo = await db.fetch_one(
        "SELECT id, workspace_id, name, root_path, is_active "
        "FROM workspace_repos WHERE workspace_id = %s AND id = %s",
        (workspace_id, repo_id),
    )
    if not repo or not repo.get("is_active"):
        return {
            "ok": False,
            "error_code": "REPO_UNAVAILABLE",
            "message": "代码仓库不存在、未启用或不属于当前工作区",
        }

    target_path, normalized_rel, error_payload = _resolve_sandbox_target(
        str(repo["root_path"]), rel_path
    )
    if error_payload is not None or target_path is None:
        return error_payload or {
            "ok": False,
            "error_code": "PATH_OUT_OF_SANDBOX",
            "message": "文件路径非法",
        }

    if not target_path.is_file():
        return {
            "ok": False,
            "error_code": "FILE_NOT_FOUND",
            "message": f"文件不存在: {normalized_rel}",
        }

    result = await anyio.to_thread.run_sync(_read_slice_sync, target_path, start_line, end_line)
    if isinstance(result, dict):
        return result

    total_lines, actual_end, truncated, content = result
    return {
        "ok": True,
        "repo_id": repo["id"],
        "repo_name": repo["name"],
        "rel_path": normalized_rel,
        "start_line": start_line,
        "end_line": actual_end,
        "total_lines": total_lines,
        "truncated": truncated,
        "content": content,
    }


def _detect_language(file_path: Path) -> str:
    """根据扩展名或特殊文件名识别编程语言。"""
    ext = file_path.suffix.lower()
    if ext in LANGUAGE_BY_EXT:
        return LANGUAGE_BY_EXT[ext]
    lower_name = file_path.name.lower()
    if lower_name == "dockerfile":
        return "dockerfile"
    if lower_name == "makefile":
        return "makefile"
    return ext.lstrip(".") or "other"


def _is_comment_line(stripped_line: str) -> bool:
    """粗粒度跳过纯注释行，减少表名提取误报。"""
    return stripped_line.startswith(("#", "//", "/*", "*", "--"))


def _scan_repo_index_sync(root: Path, extra_patterns: list[str]) -> dict[str, Any]:
    """同步扫描仓库文件数、语言分布、接口入口（<=40）与表名引用（<=40）。"""
    resolved_root = root.resolve()
    total_files = 0
    language_distribution: dict[str, int] = {}
    entry_points: list[dict[str, Any]] = []
    seen_entries: set[tuple[str, int, str]] = set()
    table_references: list[str] = []
    seen_tables: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(resolved_root):
        current_dir = Path(dirpath)
        rel_dir = "" if current_dir == resolved_root else current_dir.relative_to(resolved_root).as_posix()

        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            candidate_rel = f"{rel_dir}/{dname}" if rel_dir else dname
            if _is_sensitive_rel_path(candidate_rel) or _is_ignored_rel_path(
                candidate_rel, extra_patterns, is_dir=True
            ):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            rel_file = f"{rel_dir}/{fname}" if rel_dir else fname
            if _is_sensitive_rel_path(rel_file) or _is_ignored_rel_path(
                rel_file, extra_patterns, is_dir=False
            ):
                continue

            file_path = current_dir / fname
            if not file_path.is_file():
                continue

            total_files += 1
            lang = _detect_language(file_path)
            language_distribution[lang] = language_distribution.get(lang, 0) + 1

            try:
                if file_path.stat().st_size > MAX_FILE_SIZE_BYTES:
                    continue
            except OSError:
                continue

            if _is_binary_file(file_path):
                continue

            try:
                with file_path.open("r", encoding="utf-8", errors="replace") as f:
                    for line_no, line in enumerate(f, start=1):
                        if len(entry_points) < MAX_INDEX_ENTRY_POINTS:
                            for ep_pat in ENTRY_POINT_PATTERNS:
                                ep_match = ep_pat.search(line)
                                if ep_match:
                                    sig = ep_match.group(0).strip()[:120]
                                    key = (rel_file, line_no, sig)
                                    if key not in seen_entries:
                                        seen_entries.add(key)
                                        entry_points.append(
                                            {
                                                "rel_path": rel_file,
                                                "line_no": line_no,
                                                "signature": sig,
                                            }
                                        )
                                    break

                        stripped = line.strip()
                        if (
                            len(table_references) < MAX_INDEX_TABLE_REFS
                            and stripped
                            and not _is_comment_line(stripped)
                            and not PYTHON_FROM_IMPORT_RE.match(stripped)
                        ):
                            for tbl_pat in (SQL_TABLE_PATTERN, ORM_TABLE_PATTERN):
                                for m in tbl_pat.finditer(line):
                                    raw_tbl = m.group(1).strip("`\"'")
                                    tbl_lower = raw_tbl.lower()
                                    if not raw_tbl or tbl_lower in SQL_TABLE_STOPWORDS:
                                        continue
                                    if raw_tbl not in seen_tables:
                                        seen_tables.add(raw_tbl)
                                        table_references.append(raw_tbl)
                                        if len(table_references) >= MAX_INDEX_TABLE_REFS:
                                            break
                                if len(table_references) >= MAX_INDEX_TABLE_REFS:
                                    break
            except OSError:
                continue

    return {
        "total_files": total_files,
        "language_distribution": language_distribution,
        "entry_points": entry_points[:MAX_INDEX_ENTRY_POINTS],
        "table_references": table_references[:MAX_INDEX_TABLE_REFS],
    }


async def index_workspace_repo(workspace_id: int, repo_id: int) -> dict[str, Any]:
    """扫描工作区代码仓库摘要（文件数、语言分布、接口入口与表引用）并回写数据库索引。"""
    repo = await db.fetch_one(
        "SELECT id, workspace_id, name, root_path, ignore_patterns, is_active "
        "FROM workspace_repos WHERE workspace_id = %s AND id = %s",
        (workspace_id, repo_id),
    )
    if not repo or not repo.get("is_active"):
        return {
            "ok": False,
            "error_code": "REPO_UNAVAILABLE",
            "message": "代码仓库不存在、未启用或不属于当前工作区",
        }

    root = Path(str(repo["root_path"]))
    if not root.is_dir():
        return {
            "ok": False,
            "error_code": "INVALID_REPO_ROOT",
            "message": "仓库 root_path 不是有效的本机目录",
        }

    extra_patterns = _parse_ignore_patterns(repo.get("ignore_patterns"))
    index_meta = await anyio.to_thread.run_sync(_scan_repo_index_sync, root, extra_patterns)

    updated = await db.execute_returning(
        """
        UPDATE workspace_repos
        SET index_meta = %s::jsonb,
            last_indexed_at = NOW(),
            updated_at = NOW()
        WHERE workspace_id = %s AND id = %s
        RETURNING id, name, index_meta, last_indexed_at
        """,
        (json.dumps(index_meta, ensure_ascii=False), workspace_id, repo_id),
    )
    if not updated:
        return {
            "ok": False,
            "error_code": "REPO_UPDATE_FAILED",
            "message": "索引结果回写数据库失败",
        }

    return {
        "ok": True,
        "repo_id": updated["id"],
        "repo_name": updated["name"],
        "index_meta": updated["index_meta"],
        "last_indexed_at": updated["last_indexed_at"],
        "message": f"已完成仓库 {updated['name']} 索引扫描，共 {index_meta['total_files']} 个文件",
    }
