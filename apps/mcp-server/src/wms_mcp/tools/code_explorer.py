"""工作区脱敏代码沙箱检索、切片读取与静态索引工具（Code Explorer MCP）。"""

from __future__ import annotations

import fnmatch
import json
import ntpath
import os
import re
import shutil
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from typing import Any, Iterator

import anyio

from wms_mcp.db import db
from wms_mcp.tools.code_graph import query_symbol_from_graph

DEFAULT_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".svn",
        ".idea",
        ".metadata",
        ".settings",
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
    "app.*.js",
    "chunk-*.js",
    "*.bundle.js",
    "*.index",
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

MAX_FILE_SIZE_BYTES = 4 * 1024 * 1024
SEARCH_TIMEOUT_SECONDS = 12.0
MAX_SEARCH_RESULTS = 30
MAX_I18N_MATCHES = 2
MAX_PREVIEW_CHARS = 180
MAX_SLICE_LINES = 150
MAX_SLICE_CHARS = 6000
MAX_INDEX_ENTRY_POINTS = 80
MAX_INDEX_TABLE_REFS = 80
MAX_INDEX_RW_TABLE_REFS = 40
TRACE_REPO_TIMEOUT_SECONDS = 5.0
TRACE_MAX_RESPONSE_BYTES = 24_000

LANGUAGE_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".java": "java",
    ".kt": "kotlin",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".vue": "vue",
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

JVM_EXTENSIONS = {".java", ".kt"}
FRONTEND_EXTENSIONS = {".vue", ".js", ".ts", ".jsx", ".tsx"}
LEGACY_EXTENSIONS = {".py", ".go", ".php"}
JVM_ENTRY_PATTERNS = {
    "http": re.compile(r"@(?:Request|Get|Post|Put|Delete|Patch)Mapping\b(?:\s*\([^)]*\))?"),
    "scheduled": re.compile(r"@(?:Scheduled|Async)\b(?:\s*\([^)]*\))?"),
    "mq": re.compile(
        r"@(?!Scheduled\b|Async\b|Table\b|TableName\b)"
        r"(?:RocketMQMessageListener|RabbitListener|KafkaListener|JmsListener|XxlJob|"
        r"\w*(?:Consumer|Listener|Job|Task)\w*)\b(?:\s*\([^)]*\))?"
    ),
    "bootstrap": re.compile(r"\bSpringApplication\s*\.\s*run\s*\("),
}
FRONTEND_ENTRY_PATTERNS = {
    "frontend_route": re.compile(r"""\bpath\s*:\s*(['"`])/[^'"`]*\1"""),
    "frontend_api": re.compile(
        r"\b(?:axios|http|request|api)\s*\.\s*(?:get|post|put|delete|patch)\s*\([^)]*\)?",
        re.IGNORECASE,
    ),
}
LEGACY_HTTP_PATTERN = re.compile(
    r"@(?:app|router|bp)\.(?:get|post|put|delete|patch|route)\s*\([^)]*\)"
    r"""|\b(?:app|router)\.(?:get|post|put|delete|patch)\s*\(\s*['"][^'"]+['"]"""
)
ENTRY_KINDS = (*JVM_ENTRY_PATTERNS, *FRONTEND_ENTRY_PATTERNS)
FLOW_STAGES = (
    "frontend_entries", "api_entries", "async_and_scheduled",
    "data_writes", "data_reads", "other_refs",
)

SQL_TABLE_PATTERN = re.compile(
    r"(?<!<)\b(?:(?P<write>DELETE\s+FROM|INTO|UPDATE|TRUNCATE\s+TABLE|"
    r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|ALTER\s+TABLE)|FROM|JOIN)\s+"
    r"""(?P<table>[`"']?(?:[a-zA-Z_]|[$#]\{[^{}\r\n]+\})[\w.]*"""
    r"""(?:[$#]\{[^{}\r\n]+\}[\w.]*)*[`"']?)""",
    re.IGNORECASE,
)
ORM_TABLE_PATTERN = re.compile(
    r"""(?:@Table(?:Name)?\s*\(\s*(?:(?:name|value)\s*=\s*)?|__tablename__\s*=\s*)"""
    r"""["']([a-zA-Z_][\w.]*)["']""",
    re.IGNORECASE,
)
XML_STATEMENT_PATTERN = re.compile(r"<(select|insert|update|delete)\b[^>]*>(.*?)</\1\s*>", re.I | re.S)
XML_MARKUP_PATTERN = re.compile(r"<!--.*?-->|<!\[CDATA\[|\]\]>|</?[a-zA-Z][^>]*>", re.S)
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

    for part in parts_lower:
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


def _sandbox_search_file(
    root: Path, rel_path: str, extra_patterns: list[str], *, check_size: bool = True
) -> Path | None:
    if _is_ignored_rel_path(rel_path, extra_patterns):
        return None
    try:
        target, normalized, error = _resolve_sandbox_target(str(root), rel_path)
        if error or target is None or _is_ignored_rel_path(normalized, extra_patterns):
            return None
        if target.is_file() and (not check_size or target.stat().st_size <= MAX_FILE_SIZE_BYTES):
            return target
    except (OSError, RuntimeError):
        pass
    return None


def _is_i18n_rel_path(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").lower().split("/")
    return parts[-1].endswith((".js", ".ts", ".json")) and any(
        part in {"i18n", "langs", "locales", "lang"} for part in parts[:-1]
    )


def _rank_search_hits(
    hits: list[dict[str, Any]], limit: int, truncated: bool,
) -> tuple[list[dict[str, Any]], bool]:
    source, translations = [], []
    for hit in hits:
        if _is_i18n_rel_path(hit["rel_path"]):
            translations.append(hit)
        else:
            source.append(hit)
    ranked = (source + translations[:MAX_I18N_MATCHES])[:limit]
    return ranked, truncated or len(ranked) < len(hits)


def _search_repo_with_rg(
    rg_bin: str,
    repo: dict[str, Any],
    root: Path,
    query: str,
    extra_patterns: list[str],
    remaining_limit: int,
    timeout_sec: float,
    *,
    fallback_on_error: bool = False,
    limit_i18n: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """使用 rg 在单个仓库中检索（遵守检索截止时间保护）。"""
    cmd = [
        rg_bin,
        "--no-config",
        "--line-number",
        "--no-heading",
        "--color",
        "never",
        "--fixed-strings",
        "--ignore-case",
        "--no-ignore",
        "--hidden",
        "--max-filesize",
        str(MAX_FILE_SIZE_BYTES),
        "--max-count",
        str(remaining_limit + 1),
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
        if fallback_on_error:
            raise
        return [], True

    if proc.returncode not in (0, 1):
        if fallback_on_error:
            raise subprocess.CalledProcessError(proc.returncode, cmd)
        return [], False

    i18n_count = 0
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split(":", 2)
        if len(parts) < 3:
            continue
        raw_path, raw_line_no, raw_text = parts
        rel_path = raw_path.replace("\\", "/")
        while rel_path.startswith("./"):
            rel_path = rel_path[2:]
        if _sandbox_search_file(root, rel_path, extra_patterns) is None:
            continue
        try:
            line_no = int(raw_line_no)
        except ValueError:
            continue
        if limit_i18n and _is_i18n_rel_path(rel_path):
            i18n_count += 1
            if i18n_count > MAX_I18N_MATCHES:
                truncated = True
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


def _search_repo_with_git_grep(
    git_bin: str,
    repo: dict[str, Any],
    root: Path,
    query: str,
    extra_patterns: list[str],
    limit: int,
    timeout: float,
    *,
    limit_i18n: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """使用 Git 搜索工作目录，包括未跟踪文件。"""
    excludes = [
        f":(exclude,glob)**/{directory}/**"
        for directory in sorted(DEFAULT_IGNORE_DIRS)
    ]
    cmd = [
        git_bin, "-C", str(root), "grep", "--no-index", "--no-exclude-standard", "--color=never",
        "-z", "-n", "-I", "-F", "-i", "--", query, "--", *excludes,
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False,
    )
    if proc.returncode == 1:
        return [], False
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)

    hits: list[dict[str, Any]] = []
    i18n_count = 0
    for match in re.finditer(r"([^\x00]+)\x00([0-9]+)\x00([^\n]*)\n?", proc.stdout):
        raw_path, line_no, preview = match.groups()
        rel_path = raw_path.replace("\\", "/").removeprefix("./")
        if _sandbox_search_file(root, rel_path, extra_patterns) is None:
            continue
        if limit_i18n and _is_i18n_rel_path(rel_path):
            i18n_count += 1
            if i18n_count > MAX_I18N_MATCHES:
                continue
        if len(hits) >= limit:
            return hits, True
        hits.append(
            {
                "repo_id": repo["id"],
                "repo_name": repo["name"],
                "rel_path": rel_path,
                "line_no": int(line_no),
                "preview": _truncate_preview(preview),
            }
        )
    return hits, i18n_count > MAX_I18N_MATCHES


def _search_repo_python(
    repo: dict[str, Any],
    root: Path,
    query: str,
    extra_patterns: list[str],
    remaining_limit: int,
    deadline: float,
    *,
    limit_i18n: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """无 rg 时降级使用 Python 遍历单个仓库（遵守检索截止时间，跳过 >4 MB 与二进制文件）。"""
    query_lower = query.lower()
    i18n_count = 0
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
            child = current_dir / dname
            if not _is_local_directory(child) or _is_sensitive_rel_path(candidate_rel) or _is_ignored_rel_path(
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
            file_path = _sandbox_search_file(resolved_root, rel_file, extra_patterns)
            if file_path is None or _is_binary_file(file_path):
                continue

            is_i18n = limit_i18n and _is_i18n_rel_path(rel_file)
            try:
                with file_path.open("r", encoding="utf-8", errors="replace") as f:
                    for line_no, line in enumerate(f, start=1):
                        if query_lower in line.lower():
                            if is_i18n:
                                i18n_count += 1
                                if i18n_count > MAX_I18N_MATCHES:
                                    break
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

    return matches, truncated or i18n_count > MAX_I18N_MATCHES


def _search_sync(
    repos: list[dict[str, Any]],
    query: str,
    max_results: int,
) -> tuple[list[dict[str, Any]], bool, str]:
    """同步执行多仓库检索，依次尝试 rg、Git 和 Python。"""
    rg_bin = shutil.which("rg")
    git_bin = shutil.which("git") if not any(char in query for char in "\x00\r\n") else None
    engine = "rg" if rg_bin else "git_grep" if git_bin else "python"

    # 定义定位也复用此入口，保留其较大的候选窗口。
    fetch_limit = max(max_results, min(max_results * 4, 120))

    def scan_one(repo: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, str]:
        deadline = monotonic() + SEARCH_TIMEOUT_SECONDS
        root = Path(str(repo.get("root_path", "")))
        if not root.is_dir():
            return [], False, engine
        patterns = _parse_ignore_patterns(repo.get("ignore_patterns"))
        if rg_bin:
            try:
                hits, cut = _search_repo_with_rg(
                    rg_bin, repo, root, query, patterns, fetch_limit, SEARCH_TIMEOUT_SECONDS,
                    fallback_on_error=True, limit_i18n=True,
                )
                return hits, cut, "rg"
            except subprocess.TimeoutExpired:
                return [], True, "rg"
            except (OSError, subprocess.SubprocessError):
                pass
        if git_bin:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return [], True, engine
            try:
                hits, cut = _search_repo_with_git_grep(
                    git_bin, repo, root, query, patterns, fetch_limit, remaining, limit_i18n=True,
                )
                return hits, cut, "git_grep"
            except (OSError, subprocess.SubprocessError):
                pass
        hits, cut = _search_repo_python(repo, root, query, patterns, fetch_limit, deadline, limit_i18n=True)
        return hits, cut, "python"

    def search_one(repo: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, str]:
        hits, cut, used_engine = scan_one(repo)
        hits, cut = _rank_search_hits(hits, max_results, cut)
        return hits, cut, used_engine

    if not repos:
        return [], False, engine
    if len(repos) == 1:
        return search_one(repos[0])

    with ThreadPoolExecutor(max_workers=min(len(repos), 6)) as pool:
        scans = list(pool.map(search_one, repos))

    quota = max(2, max_results // len(repos))
    matches = [hit for hits, _, _ in scans for hit in hits[:quota]]
    matches.extend(hit for hits, _, _ in scans for hit in hits[quota:])
    matches, truncated = _rank_search_hits(matches, max_results, any(cut for _, cut, _ in scans))
    return matches, truncated, scans[-1][2]


async def _active_repos(workspace_id: int, repo_id: int | None) -> list[dict[str, Any]]:
    columns = "SELECT id, workspace_id, name, root_path, ignore_patterns, is_active "
    if repo_id is not None:
        return await db.fetch_all(
            columns + "FROM workspace_repos WHERE workspace_id = %s AND id = %s AND is_active = TRUE",
            (workspace_id, repo_id),
        )
    return await db.fetch_all(
        columns + "FROM workspace_repos WHERE workspace_id = %s AND is_active = TRUE ORDER BY id ASC",
        (workspace_id,),
    )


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

    repos = await _active_repos(workspace_id, repo_id)
    if repo_id is not None and not repos:
        return {
            "ok": False,
            "error_code": "REPO_UNAVAILABLE",
            "message": "代码仓库不存在、未启用或不属于当前工作区",
            "query": cleaned_query,
            "matches": [],
            "truncated": False,
            "engine": "none",
        }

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
    """同步读取指定行范围切片并执行 150 行与 6000 字符双截断。"""
    try:
        if target_path.stat().st_size > MAX_FILE_SIZE_BYTES:
            return {
                "ok": False,
                "error_code": "FILE_TOO_LARGE",
                "message": "文件超过 4 MB 读取限制",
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
    return _format_code_slice(lines, start_line, end_line)


def _format_code_slice(
    lines: list[str],
    start_line: int,
    end_line: int,
    max_chars: int = MAX_SLICE_CHARS,
    max_lines: int = MAX_SLICE_LINES,
    definition_line: int | None = None,
) -> tuple[int, int, bool, str]:
    total_lines = len(lines)

    if total_lines == 0 or start_line > total_lines:
        return total_lines, min(end_line, total_lines), False, ""

    truncated = False
    clamped_end = min(end_line, start_line + max_lines - 1)
    if end_line > clamped_end:
        truncated = True
    actual_end = min(clamped_end, total_lines)

    formatted_lines: list[str] = []
    current_len = 0
    last_included_line = start_line - 1
    long_context = definition_line is not None and sum(
        len(lines[i - 1]) + len(str(i)) + 3 for i in range(start_line, definition_line)
    ) > max_chars - 600

    for line_no in range(start_line, actual_end + 1):
        formatted = f"{line_no}: {lines[line_no - 1]}"
        separator_len = 1 if formatted_lines else 0
        if long_context and definition_line is not None and line_no < definition_line and len(formatted) > 600:
            formatted = formatted[:597] + "..."
            truncated = True
        available = max_chars - current_len - separator_len
        if len(formatted) > available:
            if not formatted_lines or line_no == definition_line:
                formatted_lines.append(formatted[: available - 3] + "...")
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
        "has_more": actual_end < total_lines,
        "next_start_line": (actual_end + 1) if actual_end < total_lines else None,
        "truncated": truncated,
        "content": content,
    }


def _definition_patterns(target: str) -> dict[str, list[tuple[str, re.Pattern[str]]]]:
    name = re.escape(target)
    boundary = r"(?![\w$])"
    jvm_class = r"^\s*(?:[\w]+\s+)*(?:class|interface|enum|record)\s+" + name + boundary
    java_type = r"[A-Za-z_$][\w$.]*(?:\s*<[^;={}()]+>)?(?:\s*\[\s*\])*"
    java_method = (
        r"^\s*(?:(?:public|protected|private|static|final|abstract|default|native|"
        r"synchronized|strictfp)\s+)*(?:<[^;={}()]+>\s+)?"
        r"(?!(?:if|for|while|switch|catch|return|new|throw|else|yield|assert|case)\b)"
        + java_type + r"\s+" + name + r"\s*\("
    )
    js = [
        ("class", r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+" + name + boundary),
        ("function", r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s+" + name + boundary),
        ("variable", r"^\s*(?:export\s+)?(?:const|let|var)\s+" + name + r"\s*="),
        ("method", r"^\s*(?:async\s+)?" + name + r"\s*\([^)]*\)\s*\{"),
    ]
    patterns = {
        ".java": [("class", jvm_class), ("method", java_method)],
        ".kt": [
            ("class", jvm_class),
            ("method", r"^\s*(?:[\w]+\s+)*fun\s+(?:<[^>]+>\s+)?(?:[\w.]+\.)?" + name + r"\s*\("),
        ],
        ".py": [
            ("class", r"^\s*class\s+" + name + boundary),
            ("function", r"^\s*(?:async\s+)?def\s+" + name + boundary),
        ],
        ".xml": [
            ("xml_sql", r"""<(?:select|insert|update|delete|sql)\b[^>]*?\s+id\s*=\s*(['"])"""
             + name + r"\1"),
        ],
        **dict.fromkeys((".js", ".jsx", ".ts", ".tsx", ".vue", ".mjs", ".cjs"), js),
    }
    patterns[".kts"] = patterns[".kt"]
    return {ext: [(kind, re.compile(pattern)) for kind, pattern in rules] for ext, rules in patterns.items()}


def _locate_definitions_sync(
    repos: list[dict[str, Any]],
    target_name: str,
    class_hint: str,
    max_definitions: int,
    body_lines: int,
) -> tuple[list[dict[str, Any]], int, str]:
    patterns = _definition_patterns(target_name)
    candidates = []
    engine = "none"
    for repo in repos:
        hits, _, engine = _search_sync([repo], target_name, 400)
        root = Path(str(repo["root_path"]))
        ignore_patterns = _parse_ignore_patterns(repo.get("ignore_patterns"))
        files: dict[str, list[str]] = {}
        for hit in hits:
            rel_path = hit["rel_path"]
            rules = patterns.get(Path(rel_path).suffix.lower())
            if not rules:
                continue
            if rel_path not in files:
                path = _sandbox_search_file(root, rel_path, ignore_patterns)
                try:
                    files[rel_path] = path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []
                except OSError:
                    files[rel_path] = []
            lines = files[rel_path]
            line_no = hit["line_no"]
            if not 1 <= line_no <= len(lines):
                continue
            line = lines[line_no - 1]
            if _is_comment_line(line.lstrip()) or line.lstrip().startswith("<!--"):
                continue
            kind = next((kind for kind, pattern in rules if pattern.search(line)), None)
            if kind is None:
                continue
            path_lower = rel_path.casefold()
            rank = (
                bool(class_hint and class_hint not in path_lower),
                "/test/" in f"/{path_lower}" or "/tests/" in f"/{path_lower}" or "test." in path_lower,
                line.rstrip().endswith(";"),
            )
            candidates.append((rank, hit, kind, lines))

    candidates.sort(key=lambda candidate: candidate[0])
    definitions = []
    for _, hit, kind, lines in candidates[:max_definitions]:
        line_no = hit["line_no"]
        start = max(1, line_no - 5)
        total, end, truncated, content = _format_code_slice(
            lines, start, line_no + body_lines - 1, 4500, body_lines + 5, line_no,
        )
        definitions.append({
            "definition_line": line_no,
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "has_more": end < total,
            "next_start_line": end + 1 if end < total else None,
            "truncated": truncated,
            "content": content,
            "kind": kind,
            "repo_id": hit["repo_id"],
            "repo_name": hit["repo_name"],
            "rel_path": hit["rel_path"],
        })
    return definitions, len(candidates), engine


def _definitions_from_graph_hits(
    repos: list[dict[str, Any]],
    graph_hits: list[dict[str, Any]],
    max_definitions: int,
    body_lines: int,
) -> tuple[list[dict[str, Any]], int]:
    """将图谱符号命中物化为与旧版 definitions 字段兼容的代码切片。"""
    repo_by_id = {int(repo["id"]): repo for repo in repos}
    valid: list[dict[str, Any]] = []
    for hit in graph_hits:
        raw_repo_id = hit.get("repo_id")
        try:
            hit_repo_id = int(raw_repo_id)
        except (TypeError, ValueError):
            continue
        repo = repo_by_id.get(hit_repo_id)
        if repo is None:
            continue
        rel_path = str(hit.get("rel_path") or "").strip()
        if not rel_path:
            continue
        try:
            definition_line = int(hit.get("start_line") or 0)
        except (TypeError, ValueError):
            continue
        root = Path(str(repo["root_path"]))
        ignore_patterns = _parse_ignore_patterns(repo.get("ignore_patterns"))
        path = _sandbox_search_file(root, rel_path, ignore_patterns)
        if path is None:
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if not 1 <= definition_line <= len(lines):
            continue
        start = max(1, definition_line - 5)
        total, end, truncated, content = _format_code_slice(
            lines, start, definition_line + body_lines - 1, 4500, body_lines + 5, definition_line,
        )
        valid.append({
            "definition_line": definition_line,
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "has_more": end < total,
            "next_start_line": end + 1 if end < total else None,
            "truncated": truncated,
            "content": content,
            "kind": hit.get("kind") or "symbol",
            "repo_id": repo["id"],
            "repo_name": repo["name"],
            "rel_path": rel_path,
        })
    return valid[:max_definitions], len(valid)


async def locate_symbol_definition(
    workspace_id: int,
    symbol_name: str,
    repo_id: int | None = None,
    max_definitions: int = 3,
    body_lines: int = 120,
) -> dict[str, Any]:
    """定位工作区沙箱中的代码定义及其上下文。"""
    cleaned_symbol = (symbol_name or "").strip()
    class_hint, _, target_name = cleaned_symbol.rpartition(".")
    target_name = target_name.strip()
    if not target_name:
        return {"ok": False, "error_code": "INVALID_SYMBOL", "message": "符号名不能为空"}

    repos = await _active_repos(workspace_id, repo_id)
    if repo_id is not None and not repos:
        return {
            "ok": False,
            "error_code": "REPO_UNAVAILABLE",
            "message": "代码仓库不存在、未启用或不属于当前工作区",
        }

    clamped_max = max(1, min(5, max_definitions))
    clamped_body = max(20, min(150, body_lines))

    try:
        graph_result = await query_symbol_from_graph(
            workspace_id=workspace_id,
            symbol_name=cleaned_symbol,
            repo_id=repo_id,
            max_definitions=clamped_max,
        )
    except Exception:
        graph_result = None

    if graph_result is not None:
        graph_status = graph_result.get("graph_status")
        if (
            graph_result.get("ok") is not False
            and graph_status not in ("not_built", "corrupted")
        ):
            definitions, total_found = await anyio.to_thread.run_sync(
                _definitions_from_graph_hits,
                repos,
                list(graph_result.get("definitions") or []),
                clamped_max,
                clamped_body,
            )
            if definitions:
                return {
                    "ok": True,
                    "symbol_name": cleaned_symbol,
                    "definitions": definitions,
                    "total_found": total_found,
                    "engine": "code_graph",
                }

    definitions, total_found, engine = await anyio.to_thread.run_sync(
        _locate_definitions_sync, repos, target_name, class_hint.strip().casefold(),
        clamped_max, clamped_body,
    )
    return {
        "ok": True,
        "symbol_name": cleaned_symbol,
        "definitions": definitions,
        "total_found": total_found,
        "engine": engine,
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


def _is_local_directory(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.resolve() == path
    except (OSError, RuntimeError):
        return False


def _entry_patterns(ext: str) -> dict[str, re.Pattern[str]]:
    if ext in JVM_EXTENSIONS:
        return JVM_ENTRY_PATTERNS
    if ext in FRONTEND_EXTENSIONS:
        return FRONTEND_ENTRY_PATTERNS
    if ext in LEGACY_EXTENSIONS:
        return {"http": LEGACY_HTTP_PATTERN}
    return {}


def _xml_statements(source: str) -> Iterator[re.Match[str]]:
    # Preserve line positions for flow tracing, including multiline XML comments.
    source = re.sub(
        r"<!--.*?-->", lambda m: re.sub(r"[^\n]", " ", m[0]), source, flags=re.S
    )
    return XML_STATEMENT_PATTERN.finditer(source)


def _sql_tables(source: str) -> Iterator[tuple[str, str]]:
    for match in SQL_TABLE_PATTERN.finditer(source):
        table = match["table"].strip("`\"'")
        if table.lower() not in SQL_TABLE_STOPWORDS:
            yield ("write" if match["write"] else "read"), table


def _scan_repo_index_sync(root: Path, extra_patterns: list[str]) -> dict[str, Any]:
    resolved_root = root.resolve()
    languages: Counter[str] = Counter()
    entries: dict[str, list[dict[str, Any]]] = {kind: [] for kind in ENTRY_KINDS}
    entry_counts: Counter[str] = Counter(dict.fromkeys(ENTRY_KINDS, 0))
    table_counts: Counter[str] = Counter()
    table_rw: dict[str, Counter[str]] = {"read": Counter(), "write": Counter()}
    dynamic_table_providers: list[str] = []

    for dirpath, dirnames, filenames in os.walk(resolved_root):
        current_dir = Path(dirpath)
        dirnames[:] = [
            name for name in sorted(dirnames)
            if _is_local_directory(current_dir / name)
            and not _is_sensitive_rel_path((current_dir / name).relative_to(resolved_root).as_posix())
            and not _is_ignored_rel_path(
                (current_dir / name).relative_to(resolved_root).as_posix(), extra_patterns, is_dir=True
            )
        ]
        for name in sorted(filenames):
            rel_path = (current_dir / name).relative_to(resolved_root).as_posix()
            path = _sandbox_search_file(resolved_root, rel_path, extra_patterns, check_size=False)
            if path is None:
                continue
            languages[_detect_language(path)] += 1
            ext = path.suffix.lower()
            try:
                if path.stat().st_size > MAX_FILE_SIZE_BYTES or _is_binary_file(path):
                    continue
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            if ext == ".xml":
                for statement in _xml_statements(source):
                    sql = XML_MARKUP_PATTERN.sub(" ", statement[2])
                    for mode, table in _sql_tables(sql):
                        if "{" not in table:
                            table = re.sub(r"\d+$", "<N>", table)
                        table_counts[table] += 1
                        table_rw[mode][table] += 1
                continue

            if ext in JVM_EXTENSIONS and len(dynamic_table_providers) < MAX_INDEX_TABLE_REFS:
                if re.search(r"\bIDynamicTableName\b", source):
                    dynamic_table_providers.append(rel_path)

            patterns = _entry_patterns(ext)
            for line_no, line in enumerate(source.splitlines(), 1):
                if _is_comment_line(line.lstrip()):
                    continue
                for kind, pattern in patterns.items():
                    for match in pattern.finditer(line):
                        entry_counts[kind] += 1
                        if len(entries[kind]) < MAX_INDEX_ENTRY_POINTS:
                            entries[kind].append({
                                "rel_path": rel_path,
                                "line_no": line_no,
                                "signature": match[0].strip()[:120],
                                "kind": kind,
                            })

                if ext not in JVM_EXTENSIONS | LEGACY_EXTENSIONS | {".sql"}:
                    continue
                if PYTHON_FROM_IMPORT_RE.match(line):
                    continue
                for mode, table in _sql_tables(line):
                    table_counts[table] += 1
                    table_rw[mode][table] += 1
                table_counts.update(match[1] for match in ORM_TABLE_PATTERN.finditer(line))

    # Round robin redistributes unused slots while giving each populated kind a share.
    entry_points = [
        bucket[offset]
        for offset in range(MAX_INDEX_ENTRY_POINTS)
        for bucket in entries.values()
        if offset < len(bucket)
    ][:MAX_INDEX_ENTRY_POINTS]
    return {
        "total_files": languages.total(),
        "language_distribution": dict(languages),
        "entry_points": entry_points,
        "entry_counts_by_kind": dict(entry_counts),
        "table_references": [table for table, _ in table_counts.most_common(MAX_INDEX_TABLE_REFS)],
        "table_rw_summary": {
            mode: [table for table, _ in counts.most_common(MAX_INDEX_RW_TABLE_REFS)]
            for mode, counts in table_rw.items()
        },
        "dynamic_table_providers": dynamic_table_providers,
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
        SET index_meta = COALESCE(index_meta, '{}'::jsonb) || %s::jsonb,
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


def _flow_stage(
    ext: str, line: str, symbol: str, xml_operation: str | None,
) -> str:
    for kind, pattern in _entry_patterns(ext).items():
        if pattern.search(line):
            if kind.startswith("frontend_"):
                return "frontend_entries"
            if kind in {"scheduled", "mq"}:
                return "async_and_scheduled"
            if kind in {"http", "bootstrap"}:
                return "api_entries"

    if xml_operation == "delete" and re.match(r"\s*FROM\b", line, re.I):
        return "data_writes"
    tables = list(_sql_tables(line))
    if tables:
        mode = next((mode for mode, table in tables if symbol in table.lower()), tables[0][0])
        return "data_writes" if mode == "write" else "data_reads"
    if xml_operation:
        return "data_reads" if xml_operation == "select" else "data_writes"
    return "other_refs"


def _trace_repo(
    repo: dict[str, Any], symbol: str, limit: int, rg_bin: str | None, git_bin: str | None,
) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    raw_root = repo.get("root_path")
    if not raw_root:
        return [], True
    try:
        root = Path(raw_root).resolve()
    except (OSError, RuntimeError):
        return [], True
    if not root.is_dir():
        return [], True

    patterns = _parse_ignore_patterns(repo.get("ignore_patterns"))
    hits = None
    if rg_bin:
        try:
            hits, truncated = _search_repo_with_rg(
                rg_bin, repo, root, symbol, patterns, limit,
                TRACE_REPO_TIMEOUT_SECONDS, fallback_on_error=True,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if hits is None and git_bin:
        try:
            hits, truncated = _search_repo_with_git_grep(
                git_bin, repo, root, symbol, patterns, limit, TRACE_REPO_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if hits is None:
        hits, truncated = _search_repo_python(
            repo, root, symbol, patterns, limit, monotonic() + TRACE_REPO_TIMEOUT_SECONDS,
        )

    contexts: dict[str, tuple[list[str], list[tuple[int, int, str]]]] = {}
    result: list[tuple[str, dict[str, Any]]] = []
    for hit in hits:
        rel_path = hit["rel_path"]
        ext = Path(rel_path).suffix.lower()
        if rel_path not in contexts:
            path = _sandbox_search_file(root, rel_path, patterns)
            if path is None:
                truncated = True
                continue
            try:
                source = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                truncated = True
                continue
            statements = []
            if ext == ".xml":
                start_line = 1
                offset = 0
                for match in _xml_statements(source):
                    start_line += source.count("\n", offset, match.start())
                    end_line = start_line + source.count("\n", match.start(), match.end())
                    statements.append((start_line, end_line, match[1].lower()))
                    start_line, offset = end_line, match.end()
            contexts[rel_path] = (source.split("\n"), statements)
        lines, statements = contexts[rel_path]
        line_no = hit["line_no"]
        if not 1 <= line_no <= len(lines) or symbol.lower() not in lines[line_no - 1].lower():
            truncated = True
            continue
        line = lines[line_no - 1]
        operation = next((op for start, end, op in statements if start <= line_no <= end), None)
        hit["preview"] = _truncate_preview(line, 140)
        stage = _flow_stage(ext, line, symbol.lower(), operation)
        if stage == "other_refs" and re.match(
            r"\s*(?:(?:public|private|protected|static|async|suspend|final)\s+)*"
            r"(?:def|fun|void|[\w<>]+)\s+\w+\s*\(", line,
        ):
            for previous in reversed(lines[max(0, line_no - 5):line_no - 1]):
                if not previous.lstrip().startswith("@"):
                    break
                stage = _flow_stage(ext, previous, symbol.lower(), None)
                if stage != "other_refs":
                    break
        result.append((stage, hit))
    return result, truncated


def _trace_repos_sync(
    repos: list[dict[str, Any]], symbol: str, limit: int,
) -> list[tuple[list[tuple[str, dict[str, Any]]], bool]]:
    if not repos:
        return []
    rg_bin = shutil.which("rg")
    git_bin = shutil.which("git")
    with ThreadPoolExecutor(max_workers=len(repos)) as pool:
        futures = [pool.submit(_trace_repo, repo, symbol, limit, rg_bin, git_bin) for repo in repos]
        return [future.result() for future in futures]


async def trace_cross_repo_flow(
    workspace_id: int, symbol: str, max_repos: int = 7, max_hits_per_repo: int = 8,
) -> dict[str, Any]:
    """在工作区的活跃仓库中定位同一符号，并按代码位置汇总链路线索。"""
    symbol = symbol.strip()
    valid = 0 < len(symbol) <= 256 and not any(char in symbol for char in "\x00\r\n")
    result: dict[str, Any] = {
        "ok": valid,
        "symbol": symbol[:256],
        "matched_repos_count": 0,
        "total_hits": 0,
        "truncated": False,
        "flow_stages": {stage: [] for stage in FLOW_STAGES},
    }
    if not valid:
        return result

    repo_limit = max(1, min(10, int(max_repos)))
    hit_limit = max(1, min(15, int(max_hits_per_repo)))
    repos = await db.fetch_all(
        """
        SELECT id, name, root_path, ignore_patterns
        FROM workspace_repos
        WHERE workspace_id = %s AND is_active = TRUE
        ORDER BY (strpos(lower(COALESCE(index_meta::text, '')), lower(%s)) > 0) DESC, id ASC
        LIMIT %s
        """,
        (workspace_id, symbol, repo_limit + 1),
    )
    scans = await anyio.to_thread.run_sync(_trace_repos_sync, repos[:repo_limit], symbol, hit_limit)
    result["truncated"] = len(repos) > repo_limit
    matched_repos: set[int] = set()
    remaining_bytes = TRACE_MAX_RESPONSE_BYTES - len(json.dumps(result).encode()) - 32
    for hits, truncated in scans:
        result["truncated"] |= truncated
        for stage, hit in hits:
            remaining_bytes -= len(json.dumps(hit).encode()) + 2
            if remaining_bytes < 0:
                result["truncated"] = True
                break
            result["flow_stages"][stage].append(hit)
            matched_repos.add(hit["repo_id"])
            result["total_hits"] += 1
    result["matched_repos_count"] = len(matched_repos)
    return result
