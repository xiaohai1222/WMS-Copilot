"""1A 精简门禁策略模块：日常业务免弹窗直放、治理区开关硬锁、永久禁区硬拒、可信入口校验与高危命令拦截。"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
import grant_engine

READONLY_SAFE_TOOLS = {
    "update_focus",
    "update_steps",
    "ask_question",
    "list_plugin_accounts",
    "search_web",
    "search_marketplace",
    "exit_plan_mode",
    "enter_plan_mode",
}

READ_FILE_TOOLS = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "grep_search",
    "find_by_name",
    "list_dir",
}

WRITE_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "create_file",
}

COMMAND_TOOLS = {
    "run_command",
    "run_shell_command",
    "execute_command",
    "bash",
    "shell",
}

SUBAGENT_TOOLS = {"invoke_subagent"}
WORKFLOW_TOOLS = {"run_workflow"}
MANAGEMENT_TOOLS = {
    "manage_subagents",
    "manage_task",
    "send_message",
    "schedule",
    "define_subagent",
}

_DRIVE_OR_UNC_RE = re.compile(r"^(?:[A-Za-z]:|\\\\)")

# Tier 1: hard_deny patterns
_DB_WRITE_RE = re.compile(
    r"(?:\bINSERT\s+INTO\b|\bUPDATE\b[\s\S]*?\bSET\b|\bDELETE\s+FROM\b"
    r"|\bDROP\s+(?:TABLE|DATABASE)\b|\bTRUNCATE\s+TABLE\b|\bALTER\s+TABLE\b|\.commit\s*\()",
    re.IGNORECASE,
)
_HUB_FORBIDDEN_RE = re.compile(
    r"\bhub\.py\b[\s\S]*?\b(?:grant\s+(?:approve|reset-state)|maintenance\s+enable)\b",
    re.IGNORECASE,
)
_SENSITIVE_CMD_RE = re.compile(
    r"(?:\.agent-hub[/\\]state\b|\bhmac\.key\b|\banchor\.json\b|\blocal\.override\.json\b"
    r"|LOCALAPPDATA[\s\S]*?agent-hub)",
    re.IGNORECASE,
)
_ENV_CMD_RE = re.compile(r"(?:^|[\s/\\'\"=])(\.env(?:\.[A-Za-z0-9_.-]+)?)(?=$|[\s'\"])", re.IGNORECASE)
_PYTHON_C_FORBIDDEN_RE = re.compile(
    r"\bpython(?:\.exe)?\b[\s\S]*?-c\b[\s\S]*?\b(?:approve_grant|enable_maintenance|reset_state)\b",
    re.IGNORECASE,
)

# Tier 2: Codex read-only pipe
_CODEX_READONLY_PIPE_RE = re.compile(
    r"^((?:\s*\$OutputEncoding\s*=[^;\r\n|&><`]+;\s*(?:\[Console\]::OutputEncoding\s*=[^;\r\n|&><`]+;\s*)?)?)"
    r"(?:@'(?:(?!'@)[\s\S])*'@|'[^'\n]*')\s*\|\s*(codex(?:\.exe|\.cmd)?\s+exec\s+[^\r\n|;&]*)$",
    re.IGNORECASE,
)
_CODEX_FORBIDDEN_SANDBOX_RE = re.compile(
    r"(?:^|\s)(?:-s|--sandbox)(?:\s+|=)['\"]?(?:workspace-write|danger-full-access)\b",
    re.IGNORECASE,
)
_CODEX_EXEC_CMD_RE = re.compile(r"\bcodex(?:\.exe|\.cmd)?\s+exec\b", re.IGNORECASE)
_CODEX_DANGER_SANDBOX_RE = re.compile(
    r"(?:^|\s)(?:-s|--sandbox)(?:\s+|=)['\"]?danger-full-access\b",
    re.IGNORECASE,
)
_CODEX_READONLY_SANDBOX_RE = re.compile(
    r"(?:^|\s)(?:-s|--sandbox)(?:\s+|=)['\"]?read-only\b",
    re.IGNORECASE,
)


def _has_forbidden_codex_exec(cmd: str) -> bool:
    """拦截 codex exec 中的 danger-full-access 提权及 read-only 混用覆盖。"""
    if not cmd or not _CODEX_EXEC_CMD_RE.search(cmd):
        return False
    if _CODEX_DANGER_SANDBOX_RE.search(cmd):
        return True
    if _CODEX_READONLY_SANDBOX_RE.search(cmd) and _CODEX_FORBIDDEN_SANDBOX_RE.search(cmd):
        return True
    return False

# Dangerous shell constructs for Tier 2 & Tier 3
_DANGEROUS_SHELL_RE = re.compile(
    r"(?:>>?|2>|\*>|&|\{|\}|\[[^\]]+\]::|\$\(|`|\biex\b|\bInvoke-Expression\b"
    r"|\bStart-Process\b|\bInvoke-WebRequest\b|\bcurl\b|\bwget\b)",
    re.IGNORECASE,
)
_DANGEROUS_PIPE_SHELL_RE = re.compile(
    r"(?:>>?|2>|\*>|&|\[[^\]]+\]::|\$\(|`|\biex\b|\bInvoke-Expression\b"
    r"|\bStart-Process\b|\bInvoke-WebRequest\b|\bcurl\b|\bwget\b)",
    re.IGNORECASE,
)
_TIER3_FORBIDDEN_RE = re.compile(
    r"(?:\||\n|\r|&&|\|\||\$\(|`|>>?|2>|\*>|\{|\}|&|\biex\b|\bInvoke-Expression\b)",
    re.IGNORECASE,
)

_GIT_READONLY_SUBCMDS = {"status", "diff", "log", "show", "rev-parse", "ls-files", "branch"}
_GIT_BRANCH_READONLY_FLAGS = {
    "--show-current",
    "-a",
    "--all",
    "-r",
    "--remotes",
    "-l",
    "--list",
    "-v",
    "-vv",
    "--contains",
    "--merged",
    "--no-merged",
}
_GIT_FORBIDDEN_FLAGS = {
    "-c",
    "--config",
    "--exec-path",
    "--git-dir",
    "--work-tree",
    "--upload-pack",
    "--ext-diff",
    "-C",
    "-D",
    "-d",
    "-m",
    "-M",
    "-f",
}
_PS_READONLY_CMDS = {"get-childitem", "select-string", "get-content", "rg", "rg.exe", "wc", "wc.exe"}
_PS_FILTER_CMDS = {
    "select-object",
    "measure-object",
    "sort-object",
    "format-table",
    "format-list",
    "out-string",
    "select-string",
    "wc",
    "wc.exe",
}
_WHERE_FORBIDDEN_UNQUOTED_RE = re.compile(
    r"(?:\b(?:Remove|Set|Add|New|Move|Copy|Rename|Clear|Out|Export|Invoke|Start|Stop|Restart|Kill|Write"
    r"|Register|Unregister|Import|ConvertTo|Tee|Disable|Enable|Grant|Revoke|Reset|Update|Edit|Create|Delete)-[A-Za-z]+\b"
    r"|\b(?:iex|iwr|irm|curl|wget|cmd|powershell|pwsh|python|python3|py|node|npm|npx|git|pip"
    r"|rm|del|erase|rd|rmdir|md|mkdir|mv|move|cp|copy|ren|ni|ri|mi|cpi|rni|sc|ac|clc|tee|foreach|ForEach-Object)\b"
    r"|\.(?:Delete|Create|Write\w*|Open\w*|Append\w*|Save|MoveTo|CopyTo|Replace|Invoke|Start|Kill|Execute\w*|Set\w*|Add\w*|Remove\w*|Clear)\s*\()"
    r"|[;=<>&]",
    re.IGNORECASE,
)
_HUB_READONLY_RE = re.compile(
    r"^(?:python(?:\.exe)?\s+)?(?:\S*[/\\])?hub\.py\s+"
    r"(?:status|plan|summary|reconcile|agy-stats|grant\s+status|grant\s+check|maintenance\s+status|worktree\s+list|--help|-h)\b",
    re.IGNORECASE,
)
_EXCLUDED_READONLY_RE = re.compile(
    r"(?:\bpytest\b|\btsc\b|\blint\b|\bnpm\b|\bnode\b|\bpython(?:\.exe)?\s+-c\b|\bpython(?:\.exe)?\s+\S*test_[^/\s]*\.py\b)",
    re.IGNORECASE,
)

_SAFE_CD_RE = re.compile(r'^cd\s+(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([^\s"\'\r\n]+))\s*$', re.IGNORECASE)
_PY_PREFIX = r'(?:["\']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s"\']*[/\\])?\.\.(?:[/\\]|$))[A-Za-z0-9_.-]+[/\\])*(?:python[\d.]*|py)(?:\.exe)?["\']?)(?:\s+-(?:[BEOSuv]+))*\s+'
_TIER3_PATTERNS: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    (
        "test",
        "CATEGORIZED_TEST",
        "测试命令",
        re.compile(
            rf"^(?:[\"']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s\"']*[/\\])?\.\.(?:[/\\]|$))[A-Za-z0-9_.-]+[/\\])*pytest(?:\.exe)?[\"']?(?=\s|$)"
            rf"|{_PY_PREFIX}(?:-m\s+pytest\b|[\"']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s\"']*[/\\])?\.\.(?:[/\\]|$))[^\s\"']*[/\\])?(?:run_tests\.py|test_[^/\s\"']*\.py)[\"']?(?=\s|$)))",
            re.IGNORECASE,
        ),
    ),
    (
        "lint",
        "CATEGORIZED_LINT",
        "静态检查命令",
        re.compile(r"^(?:npx(?:\.cmd)?\s+tsc\s+--noEmit|npm(?:\.cmd)?\s+run\s+lint)(?=\s|$)", re.IGNORECASE),
    ),
    (
        "dispatch",
        "CATEGORIZED_DISPATCH",
        "派单命令",
        re.compile(
            rf"^{_PY_PREFIX}[\"']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s\"']*[/\\])?\.\.(?:[/\\]|$))[^\s\"']*[/\\])?hub\.py[\"']?\s+dispatch(?=\s|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "restart",
        "CATEGORIZED_RESTART",
        "服务重启命令",
        re.compile(
            r'^(?:["\']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s"\']*[/\\])?\.\.(?:[/\\]|$))[A-Za-z0-9_.-]+[/\\])*node(?:\.exe)?["\']?)\s+["\']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s"\']*[/\\])?\.\.(?:[/\\]|$))[^\s"\']*[/\\])?dev-control[/\\]manager\.cjs["\']?\s+restart(?=\s|$)',
            re.IGNORECASE,
        ),
    ),
    (
        "grant_request",
        "CATEGORIZED_GRANT_REQUEST",
        "申请授权命令",
        re.compile(
            rf"^{_PY_PREFIX}[\"']?(?:[A-Za-z]:[/\\])?(?:(?!(?:[^/\s\"']*[/\\])?\.\.(?:[/\\]|$))[^\s\"']*[/\\])?hub\.py[\"']?\s+grant\s+request(?=\s|$)",
            re.IGNORECASE,
        ),
    ),
)


def _is_forbidden_env_name(name: str) -> bool:
    low = name.lower()
    return (low == ".env" or low.startswith(".env.")) and low != ".env.example"


def _norm_long_lower(path_str: str) -> str:
    return grant_engine._get_long_path_name(os.path.realpath(path_str)).rstrip("\\/").lower()


def _is_under_dir(candidate_low: str, dir_low: str) -> bool:
    return candidate_low == dir_low or candidate_low.startswith(dir_low + "\\") or candidate_low.startswith(dir_low + "/")


def check_read_path(repo_root: Path, raw_path: str, *, anchor_dir: Path | None = None) -> dict[str, Any]:
    # 只读路径校验：放行仓库根目录（含 '.'）及仓内正常文件，拦截锚点、状态库与敏感 .env* 文件。
    if not isinstance(raw_path, str) or not raw_path.strip() or any(ord(c) < 32 for c in raw_path):
        return {"allowed": False, "code": "INVALID_PATH", "reason": "空路径或包含控制字符"}
    if ".." in re.split(r"[/\\]", raw_path):
        return {"allowed": False, "code": "INVALID_PATH", "reason": "禁止路径包含上级目录穿越 '..'"}

    effective_anchor = anchor_dir if anchor_dir is not None else grant_engine._default_anchor_dir(repo_root)
    anchor_low = _norm_long_lower(str(effective_anchor))
    repo_real = os.path.realpath(str(repo_root))
    repo_low = grant_engine._get_long_path_name(repo_real).rstrip("\\/").lower()

    is_abs = bool(_DRIVE_OR_UNC_RE.match(raw_path) or raw_path.startswith("/") or raw_path.startswith("\\"))
    candidate_abs = os.path.realpath(raw_path if is_abs else str(repo_root / raw_path))
    cand_low = grant_engine._get_long_path_name(candidate_abs).rstrip("\\/").lower()

    if _is_under_dir(cand_low, anchor_low):
        return {"allowed": False, "code": "PERMANENTLY_FORBIDDEN_PATH", "reason": "永久禁止读取锚点目录"}

    if _is_under_dir(cand_low, repo_low):
        if cand_low == repo_low:
            return {"allowed": True, "code": "ALLOW", "reason": "仓库根目录只读"}
        rel_candidate = os.path.relpath(candidate_abs, repo_real).replace("\\", "/") if is_abs else raw_path
        try:
            norm = grant_engine.normalize_and_validate_repo_path(repo_root, rel_candidate)
        except grant_engine.GrantError as exc:
            return {"allowed": False, "code": exc.code, "reason": exc.message}

        low = norm.lower()
        if (
            low == ".agent-hub/state"
            or low.startswith(".agent-hub/state/")
            or low in {".agent-hub/local.override.json", ".agent-hub/local.override.json.lock"}
            or _is_forbidden_env_name(Path(low).name)
        ):
            return {"allowed": False, "code": "PERMANENTLY_FORBIDDEN_PATH", "reason": f"永久禁止读取路径: {norm}"}
        return {"allowed": True, "code": "ALLOW", "reason": "仓内合法只读路径"}

    basename = Path(candidate_abs).name
    if _is_forbidden_env_name(basename):
        return {"allowed": False, "code": "PERMANENTLY_FORBIDDEN_PATH", "reason": f"禁止读取敏感环境文件: {basename}"}
    return {"allowed": True, "code": "ALLOW", "reason": "仓外合法只读路径"}


def _lexical_long_norm(raw_abs: str) -> str:
    """Lexically normalize an absolute path and expand 8.3 short names without resolving symlinks."""
    norm = os.path.normpath(raw_abs)
    p = Path(norm)
    missing: list[str] = []
    cur = p
    while not cur.exists() and not os.path.islink(cur):
        parent = cur.parent
        if parent == cur:
            break
        missing.append(cur.name)
        cur = parent
    long_base = grant_engine._get_long_path_name(str(cur)) if (cur.exists() or os.path.islink(cur)) else str(cur)
    if missing:
        return os.path.normpath(os.path.join(long_base, *reversed(missing)))
    return os.path.normpath(long_base)


def is_governance_write_enabled(repo_root: Path, local_override_path: Path | None = None) -> bool:
    """仅当 .agent-hub/local.override.json 中 governance_write_enabled 严格为 True 时放行治理路径写入。"""
    target = local_override_path or (repo_root / ".agent-hub" / "local.override.json")
    try:
        if not target.exists():
            return False
        data = json.loads(target.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("governance_write_enabled") is True
    except Exception:
        return False


def _validate_basic_write_path(raw_path: str) -> str | None:
    """Validate basic path hygiene (control chars, traversal, UNC, ADS, wildcards, reserved names)."""
    if not isinstance(raw_path, str) or not raw_path.strip() or any(ord(c) < 32 for c in raw_path):
        return "空路径或包含控制字符"
    if ".." in re.split(r"[/\\]", raw_path):
        return "禁止路径包含上级目录穿越 '..'"
    if raw_path.startswith("\\\\") or raw_path.startswith("//"):
        return "禁止 UNC 网络路径"
    if "*" in raw_path or "?" in raw_path:
        return "禁止通配符路径"
    rest_after_drive = raw_path[2:] if re.match(r"^[A-Za-z]:", raw_path) else raw_path
    if ":" in rest_after_drive:
        return "禁止 NTFS ADS 冒号路径"
    for seg in [p for p in re.split(r"[/\\]", rest_after_drive) if p and p != "."]:
        if seg.endswith(" ") or seg.endswith("."):
            return f"禁止路径段尾随空格或句点: {raw_path!r}"
        stem = seg.split(".", 1)[0].upper()
        if stem in grant_engine._WIN_RESERVED_NAMES:
            return f"禁止 Windows 保留设备名: {raw_path!r}"
    return None


def _has_reparse_in_ancestors(target: Path) -> bool:
    """Return True if target or any existing ancestor is a symlink/junction reparse point."""
    cur = target
    while True:
        if (cur.exists() or os.path.islink(cur)) and grant_engine._is_reparse_point(cur):
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def check_write_path_and_grant(
    engine: grant_engine.GrantEngine,
    raw_path: str,
    *,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    basic_err = _validate_basic_write_path(raw_path)
    if basic_err:
        return {"decision": "deny", "code": "INVALID_PATH", "reason": basic_err, "rel_path": None}

    is_abs = bool(_DRIVE_OR_UNC_RE.match(raw_path) or raw_path.startswith("/") or raw_path.startswith("\\"))
    if is_abs:
        anchor_low = _norm_long_lower(str(engine.anchor_dir))
        try:
            cand_lex = _lexical_long_norm(raw_path)
            cand_real = grant_engine._get_long_path_name(os.path.realpath(raw_path))
        except Exception as exc:
            return {"decision": "deny", "code": "INVALID_PATH", "reason": f"路径解析失败: {exc}", "rel_path": None}

        cand_lex_low = cand_lex.rstrip("\\/").lower()
        cand_real_low = cand_real.rstrip("\\/").lower()

        if _is_under_dir(cand_lex_low, anchor_low) or _is_under_dir(cand_real_low, anchor_low):
            return {"decision": "deny", "code": "PERMANENTLY_FORBIDDEN_PATH", "reason": "永久禁止写入锚点目录", "rel_path": None}

        repo_lex = _lexical_long_norm(os.path.abspath(str(engine.repo_root))).rstrip("\\/")
        repo_lex_low = repo_lex.lower()
        repo_real = grant_engine._get_long_path_name(os.path.realpath(str(engine.repo_root))).rstrip("\\/")
        repo_real_low = repo_real.lower()

        rel_candidate: str | None = None
        if _is_under_dir(cand_lex_low, repo_lex_low):
            rel_candidate = cand_lex[len(repo_lex):].lstrip("\\/").replace("\\", "/")
        elif _is_under_dir(cand_lex_low, repo_real_low):
            rel_candidate = cand_lex[len(repo_real):].lstrip("\\/").replace("\\", "/")
        elif _is_under_dir(cand_real_low, repo_real_low):
            rel_candidate = cand_real[len(repo_real):].lstrip("\\/").replace("\\", "/")
        elif _is_under_dir(cand_real_low, repo_lex_low):
            rel_candidate = cand_real[len(repo_lex):].lstrip("\\/").replace("\\", "/")

        if rel_candidate is not None:
            if not rel_candidate:
                return {"decision": "deny", "code": "INVALID_PATH", "reason": "路径不能指向仓库根目录本身", "rel_path": None}
        else:
            # 仓外合法路径放行前，保留符号链接/目录联接、多硬链接及 .env* / .git 永久禁区校验
            lex_path = Path(cand_lex)
            if _has_reparse_in_ancestors(lex_path):
                return {"decision": "deny", "code": "INVALID_PATH", "reason": "禁止符号链接或目录联接", "rel_path": None}
            if lex_path.exists() and lex_path.is_file():
                try:
                    if os.stat(lex_path).st_nlink > 1:
                        return {"decision": "deny", "code": "INVALID_PATH", "reason": "禁止 NTFS 硬链接文件", "rel_path": None}
                except OSError as exc:
                    return {"decision": "deny", "code": "INVALID_PATH", "reason": f"无法读取文件属性: {exc}", "rel_path": None}
            if _is_forbidden_env_name(lex_path.name) or _is_forbidden_env_name(Path(cand_real).name):
                return {"decision": "deny", "code": "PERMANENTLY_FORBIDDEN_PATH", "reason": "永久禁止写入敏感环境文件", "rel_path": None}
            if any(seg.lower() == ".git" for seg in re.split(r"[/\\]", cand_lex) if seg) or any(
                seg.lower() == ".git" for seg in re.split(r"[/\\]", cand_real) if seg
            ):
                return {"decision": "deny", "code": "PERMANENTLY_FORBIDDEN_PATH", "reason": "永久禁止写入 .git 目录", "rel_path": None}
            return {"decision": "allow", "code": "ALLOW_EXTERNAL_PATH", "reason": "仓外合法路径放行", "rel_path": None}
    else:
        rel_candidate = raw_path

    # 1A 精简分层写门禁：先做 Windows 路径规范化与 symlink/ADS 校验，再按永久禁区 / 日常与治理路径放行。
    try:
        norm = grant_engine.normalize_and_validate_repo_path(engine.repo_root, rel_candidate)
    except grant_engine.GrantError as exc:
        return {"decision": "deny", "code": exc.code, "reason": exc.message, "rel_path": rel_candidate}

    low = norm.lower()
    if grant_engine._is_permanent_forbidden(low):
        return {
            "decision": "deny",
            "code": "PERMANENTLY_FORBIDDEN_PATH",
            "reason": f"永久禁止写入路径: {norm}",
            "rel_path": norm,
        }
    return {
        "decision": "allow",
        "code": "ALLOW_WORKSPACE_BUSINESS",
        "reason": "仓内合法路径免票写入",
        "rel_path": norm,
    }


def _split_outside_quotes(text: str, sep: str) -> list[str] | None:
    """Split text by single-char separator outside single/double quotes; return None on unclosed quote."""
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    for ch in text:
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif ch == sep and not in_single and not in_double:
            parts.append("".join(buf))
            buf.clear()
        else:
            buf.append(ch)
    if in_single or in_double:
        return None
    parts.append("".join(buf))
    return parts


def _strip_quoted_strings(text: str) -> str | None:
    """Replace single/double quoted segments with empty quotes; return None on unclosed quote."""
    out: list[str] = []
    in_single = False
    in_double = False
    for ch in text:
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append("'")
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append('"')
        elif not in_single and not in_double:
            out.append(ch)
    if in_single or in_double:
        return None
    return "".join(out)


def _has_forbidden_env_ref(text: str) -> bool:
    return any(_is_forbidden_env_name(m.group(1)) for m in _ENV_CMD_RE.finditer(text))


def _unwrap_outer_parens_prop(stmt: str) -> tuple[bool, str]:
    """Unwrap one outer (...) with optional .Length/.Count; returns (ok, inner_or_original)."""
    s = stmt.strip()
    if not s.startswith("("):
        return True, s
    m = re.match(r"^([\s\S]+?)(?:\.(?:length|count))?$", s, re.IGNORECASE)
    if not m:
        return False, s
    core = m.group(1).strip()
    if not (core.startswith("(") and core.endswith(")")):
        return False, s
    depth = 0
    in_single = False
    in_double = False
    for idx, ch in enumerate(core):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(core) - 1:
                    return False, s
                if depth < 0:
                    return False, s
    if in_single or in_double or depth != 0:
        return False, s
    inner = core[1:-1].strip()
    return bool(inner), inner


def _is_codex_readonly_pipe(cmd: str) -> bool:
    m = _CODEX_READONLY_PIPE_RE.match(cmd)
    if not m:
        return False
    prefix, exec_part = m.group(1), m.group(2)
    if prefix and (
        "$(" in prefix
        or "`" in prefix
        or re.search(r"\b(?:iex|Invoke-Expression|Start-Process|Invoke-WebRequest|curl|wget)\b", prefix, re.IGNORECASE)
    ):
        return False
    if not re.search(r"(?:^|\s)-s\s+read-only\b", exec_part, re.IGNORECASE):
        return False
    if _CODEX_FORBIDDEN_SANDBOX_RE.search(exec_part):
        return False
    if any(op in exec_part for op in (";", "&&", "||", "|", "&", "\n", "\r", "<")):
        return False
    if _DANGEROUS_SHELL_RE.search(exec_part):
        return False
    if (
        _DB_WRITE_RE.search(exec_part)
        or _HUB_FORBIDDEN_RE.search(exec_part)
        or _PYTHON_C_FORBIDDEN_RE.search(exec_part)
        or _SENSITIVE_CMD_RE.search(exec_part)
        or _has_forbidden_env_ref(exec_part)
    ):
        return False
    return True


def _tokenize_shell_args(seg: str) -> list[str] | None:
    """Split a shell segment into arguments, stripping paired quotes without treating backslash as escape."""
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    quote = ""
    for ch in seg:
        if quote:
            if quote == '"' and ch == "$":
                return None
            if ch == quote:
                quote = ""
            else:
                buf.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            in_token = True
            continue
        if ch in ("`", "$"):
            return None
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf = []
                in_token = False
            continue
        buf.append(ch)
        in_token = True
    if quote:
        return None
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _is_readonly_head_segment(seg: str) -> bool:
    s = seg.strip()
    if not s:
        return True
    unquoted = _strip_quoted_strings(s)
    if unquoted is None or _EXCLUDED_READONLY_RE.search(unquoted):
        return False

    tokens = _tokenize_shell_args(s)
    if not tokens:
        return False
    head = tokens[0].lower()

    if head in {"git", "git.exe"}:
        if len(tokens) < 2 or any(ch in unquoted for ch in ("(", ")", "{", "}", "<", ">")):
            return False
        sub = tokens[1].lower()
        if sub not in _GIT_READONLY_SUBCMDS:
            return False
        for tok in tokens[2:]:
            tok_low = tok.lower()
            if tok in _GIT_FORBIDDEN_FLAGS or any(tok.startswith(f + "=") for f in _GIT_FORBIDDEN_FLAGS):
                return False
            if sub in {"diff", "log", "show"} and (tok_low == "--output" or tok_low.startswith("--output=")):
                return False
            if sub == "branch" and not (
                tok in _GIT_BRANCH_READONLY_FLAGS
                or tok.startswith(("--contains=", "--merged=", "--no-merged="))
            ):
                return False
        return True

    if head in _PS_READONLY_CMDS:
        if ".." in s or _SENSITIVE_CMD_RE.search(s) or _has_forbidden_env_ref(s):
            return False
        if any(ch in unquoted for ch in ("(", ")", "{", "}", "<", ">")):
            return False
        if head in {"rg", "rg.exe"} and any(
            tok.lower() in {"--pre", "--hostname-bin"} or tok.lower().startswith(("--pre=", "--hostname-bin="))
            for tok in tokens[1:]
        ):
            return False
        return True

    if _HUB_READONLY_RE.match(s):
        if ".." in s or _SENSITIVE_CMD_RE.search(s) or _has_forbidden_env_ref(s):
            return False
        if any(ch in unquoted for ch in ("(", ")", "{", "}", "<", ">")):
            return False
        return True

    return False


def _is_safe_where_object(seg: str) -> bool:
    s = seg.strip()
    m = re.match(r"^where-object(?=\s|\{|$)\s*([\s\S]*)$", s, re.IGNORECASE)
    if not m:
        return False
    body = (m.group(1) or "").strip()
    if not body:
        return False
    if ".." in s or _SENSITIVE_CMD_RE.search(s) or _has_forbidden_env_ref(s):
        return False
    if _DANGEROUS_PIPE_SHELL_RE.search(s):
        return False
    unquoted = _strip_quoted_strings(body)
    if unquoted is None:
        return False
    if _EXCLUDED_READONLY_RE.search(unquoted) or _WHERE_FORBIDDEN_UNQUOTED_RE.search(unquoted):
        return False
    if "{" in unquoted or "}" in unquoted:
        if not (body.startswith("{") and body.endswith("}")):
            return False
        inner_unquoted = unquoted[1:-1]
        if "{" in inner_unquoted or "}" in inner_unquoted:
            return False
    return True


def _is_readonly_filter_segment(seg: str) -> bool:
    s = seg.strip()
    if not s:
        return False
    if re.match(r"^where-object(?:\s|$|\{)", s, re.IGNORECASE):
        return _is_safe_where_object(s)
    unquoted = _strip_quoted_strings(s)
    if unquoted is None or _EXCLUDED_READONLY_RE.search(unquoted):
        return False
    if any(ch in unquoted for ch in ("(", ")", "{", "}", "<", ">")):
        return False
    if ".." in s or _SENSITIVE_CMD_RE.search(s) or _has_forbidden_env_ref(s):
        return False
    head = s.split()[0].lower()
    return head in _PS_FILTER_CMDS


def _is_readonly_segment(seg: str) -> bool:
    s = seg.strip()
    if not s:
        return True
    if _DANGEROUS_SHELL_RE.search(s):
        return False
    pipe_segs = _split_outside_quotes(s, "|")
    if pipe_segs is None or len(pipe_segs) != 1:
        return False
    return _is_readonly_head_segment(s)


def _is_readonly_statement(stmt: str) -> bool:
    s = stmt.strip()
    if not s:
        return True
    ok, target = _unwrap_outer_parens_prop(s)
    if not ok:
        return False
    if target != s:
        if ".." in target or _SENSITIVE_CMD_RE.search(target) or _has_forbidden_env_ref(target):
            return False
        semi_check = _split_outside_quotes(target, ";")
        if semi_check is None or len(semi_check) != 1:
            return False
    pipe_segs = _split_outside_quotes(target, "|")
    if pipe_segs is None or not pipe_segs:
        return False
    if any(not p.strip() for p in pipe_segs):
        return False
    if not _is_readonly_head_segment(pipe_segs[0]):
        return False
    return all(_is_readonly_filter_segment(p) for p in pipe_segs[1:])


def _is_safe_cd(seg: str) -> bool:
    m = _SAFE_CD_RE.match(seg.strip())
    if not m:
        return False
    target = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    if not target or target.startswith(("/", "\\", "~", "-")) or _DRIVE_OR_UNC_RE.match(target):
        return False
    if ".." in re.split(r"[/\\]", target):
        return False
    if _SENSITIVE_CMD_RE.search(target) or _has_forbidden_env_ref(target):
        return False
    return True


def _is_destructive_git_statement(stmt: str) -> bool:
    # 逐语句解析 git 子命令与参数，拦截 reset --hard / checkout -- . / restore . / clean -f / branch -D / 强推等破坏性操作。
    s = stmt.strip()
    if not s:
        return False
    tokens = _tokenize_shell_args(s)
    if tokens is None:
        return bool(
            re.search(r"\bgit(?:\.exe)?\b", s, re.IGNORECASE)
            and re.search(r"\b(?:reset|checkout|restore|clean|branch|push)\b", s, re.IGNORECASE)
        )
    if not tokens:
        return False
    head_low = tokens[0].replace("\\", "/").lower()
    if not (head_low in {"git", "git.exe"} or head_low.endswith(("/git", "/git.exe"))):
        return False

    idx = 1
    opts_with_arg = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in opts_with_arg:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return False
    sub = tokens[idx].lower()
    rest = tokens[idx + 1 :]
    if sub == "reset":
        return "--hard" in [t.lower() for t in rest]
    if sub == "checkout":
        if "--" in rest:
            dash_idx = rest.index("--")
            return "." in rest[dash_idx + 1 :]
        return False
    if sub == "restore":
        return "." in rest
    if sub == "clean":
        for t in rest:
            tl = t.lower()
            if tl == "--force" or (tl.startswith("-") and not tl.startswith("--") and "f" in tl[1:]):
                return True
        return False
    if sub == "branch":
        return "-D" in rest
    if sub == "push":
        for t in rest:
            tl = t.lower()
            if (
                tl == "--force"
                or tl == "--force-with-lease"
                or tl.startswith("--force-with-lease=")
                or (tl.startswith("-") and not tl.startswith("--") and "f" in tl[1:])
                or (t.startswith("+") and len(t) > 1)
            ):
                return True
        return False
    return False


def _has_destructive_git(cmd: str) -> bool:
    if not cmd:
        return False
    stmts = _split_outside_quotes(cmd, ";")
    if stmts is not None:
        for stmt in stmts:
            sub_stmts = re.split(r"(?:&&|\|\||\n|\r)", stmt)
            for sub in sub_stmts:
                if _is_destructive_git_statement(sub):
                    return True
        return False
    return bool(
        re.search(r"\bgit(?:\.exe)?\b", cmd, re.IGNORECASE)
        and re.search(r"\b(?:reset|checkout|restore|clean|branch|push)\b", cmd, re.IGNORECASE)
    )


def _has_protected_governance_ref(text: str) -> bool:
    return bool(
        re.search(
            r"(?:^|[\s/\\'\"=])(?:\.agent-hub|\.agents|\.cursor[/\\]rules|AGENTS\.md|CLAUDE\.md|docs[/\\]agent_playbook\.md)(?=$|[\s/\\'\"])",
            text,
            re.IGNORECASE,
        )
    )


def _is_safe_repo_arg(arg: str, repo_root: Path) -> bool:
    if not arg or ".." in re.split(r"[/\\]", arg):
        return False
    if _DRIVE_OR_UNC_RE.match(arg) or arg.startswith(("/", "\\")):
        repo_low = _norm_long_lower(str(repo_root))
        cand_low = _norm_long_lower(arg)
        return _is_under_dir(cand_low, repo_low)
    return True


_DISPATCH_SAFE_VALUE_FLAGS = {
    "--role", "--task", "--prompt", "--prompt-file", "--owned-files",
    "--agent", "--timeout", "--batch-id", "--plan-item-id", "--attempt-id", "--conversation-id",
}
_DISPATCH_SAFE_BOOL_FLAGS = {"--json", "--worktree"}


def _is_exact_repo_script(arg: str, expected_rel: str, repo_root: Path, cwd: Path | None = None) -> bool:
    # 结合当前工作目录（含 cd 切换）精确核验脚本必须是仓库根下的受信任入口，防子目录同名脚本伪造绕过。
    if not arg or ".." in re.split(r"[/\\]", arg):
        return False
    base_dir = cwd or repo_root
    if _DRIVE_OR_UNC_RE.match(arg) or arg.startswith(("/", "\\")):
        try:
            rel = os.path.relpath(os.path.realpath(arg), os.path.realpath(str(repo_root))).replace("\\", "/").lower()
        except ValueError:
            return False
        return rel == expected_rel.lower()
    joined = os.path.normpath(os.path.join(str(base_dir), arg))
    try:
        rel = os.path.relpath(joined, os.path.normpath(str(repo_root))).replace("\\", "/").lower()
    except ValueError:
        return False
    return rel == expected_rel.lower()


def _is_unsafe_output_value(val: str, repo_root: Path) -> bool:
    if not val:
        return False
    if _has_protected_governance_ref(val) or not _is_safe_repo_arg(val, repo_root):
        return True
    if "=" in val:
        rhs = val.split("=", 1)[1].strip()
        if rhs and (_has_protected_governance_ref(rhs) or not _is_safe_repo_arg(rhs, repo_root)):
            return True
    if ":" in val:
        rhs = val.split(":", 1)[1].strip()
        if rhs and (_has_protected_governance_ref(rhs) or not _is_safe_repo_arg(rhs, repo_root)):
            return True
    return False


def _has_unsafe_test_output_arg(tokens: list[str], repo_root: Path) -> bool:
    # 拦截测试命令通过 --junitxml/--junit-xml/--cov-report/-o 等输出参数或复合写法写入治理目录或仓外路径。
    out_flags = (
        "--junitxml",
        "--junit-xml",
        "--log-file",
        "--basetemp",
        "--cov-report",
        "--html",
        "--resultlog",
        "--result-log",
        "-o",
        "--override-ini",
    )
    for idx, tok in enumerate(tokens):
        tl = tok.lower()
        val = ""
        if "=" in tl and any(tl.startswith(f + "=") for f in out_flags):
            val = tok.split("=", 1)[1]
        elif tl in out_flags and idx + 1 < len(tokens):
            val = tokens[idx + 1]
        if val and _is_unsafe_output_value(val, repo_root):
            return True
    return False


def _classify_tier3_segment(seg: str, repo_root: Path | None = None, cwd: Path | None = None) -> tuple[str, str, str] | None:
    s = seg.strip()
    if not s:
        return None
    tokens = _tokenize_shell_args(s)
    if not tokens:
        return None
    root = repo_root or Path.cwd()
    cur_cwd = cwd or root
    head_norm = tokens[0].replace("\\", "/").lower()
    head_base = head_norm.rsplit("/", 1)[-1]

    # 1. test: pytest / python -m pytest / python test_*.py
    is_pytest_bin = head_base in {"pytest", "pytest.exe"}
    if is_pytest_bin:
        if head_norm not in {"pytest", "pytest.exe"}:
            if not (
                _is_exact_repo_script(tokens[0], "apps/mcp-server/.venv/scripts/pytest.exe", root, cur_cwd)
                or _is_exact_repo_script(tokens[0], "apps/agent/.venv/scripts/pytest.exe", root, cur_cwd)
            ):
                return None
        if _has_unsafe_test_output_arg(tokens[1:], root):
            return None
        if all(_is_safe_repo_arg(t, root) for t in tokens[1:] if not t.startswith("-")):
            return "test", "CATEGORIZED_TEST", "测试命令"
        return None

    is_py_bin = head_base in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}
    if is_py_bin:
        idx = 1
        while idx < len(tokens) and re.match(r"^-[BEOSuv]+$", tokens[idx]):
            idx += 1
        if idx < len(tokens):
            arg1 = tokens[idx]
            arg1_norm = arg1.replace("\\", "/").lower()
            arg1_base = arg1_norm.rsplit("/", 1)[-1]
            if arg1 == "-m" and idx + 1 < len(tokens) and tokens[idx + 1].lower() == "pytest":
                if _has_unsafe_test_output_arg(tokens[idx + 2 :], root):
                    return None
                if all(_is_safe_repo_arg(t, root) for t in tokens[idx + 2 :] if not t.startswith("-")):
                    return "test", "CATEGORIZED_TEST", "测试命令"
                return None
            if (arg1_base.startswith("test_") and arg1_base.endswith(".py")) or arg1_base == "run_tests.py":
                if _has_unsafe_test_output_arg(tokens[idx + 1 :], root):
                    return None
                if _is_safe_repo_arg(arg1, root) and all(_is_safe_repo_arg(t, root) for t in tokens[idx + 1 :] if not t.startswith("-")):
                    return "test", "CATEGORIZED_TEST", "测试命令"
                return None
            if _is_exact_repo_script(arg1, ".agent-hub/bin/hub.py", root, cur_cwd):
                sub_tokens = tokens[idx + 1 :]
                if len(sub_tokens) >= 2 and sub_tokens[0].lower() == "grant" and sub_tokens[1].lower() == "request":
                    return "grant_request", "CATEGORIZED_GRANT_REQUEST", "申请授权命令"
                if sub_tokens and sub_tokens[0].lower() == "dispatch":
                    d_idx = 1
                    while d_idx < len(sub_tokens):
                        dtok = sub_tokens[d_idx]
                        if dtok in _DISPATCH_SAFE_BOOL_FLAGS:
                            d_idx += 1
                            continue
                        if dtok in _DISPATCH_SAFE_VALUE_FLAGS:
                            if d_idx + 1 >= len(sub_tokens):
                                return None
                            val = sub_tokens[d_idx + 1]
                            if dtok == "--owned-files":
                                for raw_pat in val.split(","):
                                    pat = raw_pat.strip()
                                    if not pat:
                                        continue
                                    prefix = pat.split("*", 1)[0].rstrip("/\\") or pat
                                    if _has_protected_governance_ref(pat) or _has_protected_governance_ref(prefix):
                                        return None
                                    if ".." in re.split(r"[/\\]", pat) or _DRIVE_OR_UNC_RE.match(pat):
                                        return None
                            d_idx += 2
                            continue
                        return None
                    return "dispatch", "CATEGORIZED_DISPATCH", "合规隔离派单命令"
        return None

    # 2. lint / build: npx tsc --noEmit | npm run lint | npm run build
    if head_base in {"npx", "npx.cmd"}:
        if len(tokens) >= 3 and tokens[1].lower() == "tsc" and tokens[2] == "--noEmit":
            if all(_is_safe_repo_arg(t, root) for t in tokens[3:] if not t.startswith("-")):
                return "lint", "CATEGORIZED_LINT", "静态检查命令"
        return None
    if head_base in {"npm", "npm.cmd"}:
        if len(tokens) == 3 and tokens[1].lower() == "run" and tokens[2].lower() in {"lint", "build"}:
            return "lint", "CATEGORIZED_LINT", "静态检查或构建命令"
        return None

    # 3. restart: node dev-control/manager.cjs restart <service...>
    if head_base in {"node", "node.exe"}:
        if len(tokens) >= 4:
            if _is_exact_repo_script(tokens[1], "dev-control/manager.cjs", root, cur_cwd):
                if tokens[2].lower() == "restart" and all(t.lower() in {"mcp", "agent", "web", "all", "hub"} for t in tokens[3:]):
                    return "restart", "CATEGORIZED_RESTART", "服务重启命令"
        return None

    return None


def _extract_safe_cd_target(seg: str) -> str | None:
    m = _SAFE_CD_RE.match(seg.strip())
    if not m:
        return None
    target = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    if not target or target.startswith(("/", "\\", "~", "-")) or _DRIVE_OR_UNC_RE.match(target):
        return None
    if ".." in re.split(r"[/\\]", target):
        return None
    if _SENSITIVE_CMD_RE.search(target) or _has_forbidden_env_ref(target):
        return None
    return target


def _classify_tier3_command(cmd: str, repo_root: Path | None = None) -> tuple[str, str, str] | None:
    if _TIER3_FORBIDDEN_RE.search(cmd):
        return None
    raw_segments = _split_outside_quotes(cmd, ";")
    if raw_segments is None:
        return None
    segments = [seg.strip() for seg in raw_segments if seg.strip()]
    if not segments:
        return None
    root = repo_root or Path.cwd()
    cur_cwd = root
    matched: dict[str, tuple[str, str]] = {}
    for seg in segments:
        cat_hit = _classify_tier3_segment(seg, root, cur_cwd)
        if cat_hit is not None:
            cat, code, reason = cat_hit
            matched[cat] = (code, reason)
        elif (cd_target := _extract_safe_cd_target(seg)) is not None:
            cur_cwd = Path(os.path.normpath(os.path.join(str(cur_cwd), cd_target)))
            continue
        elif _is_readonly_segment(seg):
            continue
        else:
            return None
    if len(matched) != 1:
        return None
    cat, (code, reason) = next(iter(matched.items()))
    return cat, code, reason


_GOV_WRITE_INTENT_RE = re.compile(
    r"(?:>>?|2>|\*>|\b(?:Set-Content|Add-Content|Out-File|Remove-Item|Move-Item|Copy-Item|Rename-Item|Clear-Content|New-Item)\b"
    r"|\b(?:rm|del|erase|rd|rmdir|mv|move|cp|copy|ren|ri|mi|cpi|rni|sc|ac|clc|ni|tee)\b"
    r"|\bsed\s+-i\b|\bpython(?:\.exe)?\b[\s\S]*?-c\b[\s\S]*?\b(?:write_text|write_bytes|open\(|unlink|rmdir|rename|replace)\b"
    r"|\bnode(?:\.exe)?\b[\s\S]*?(?:-e|--eval)\b"
    r"|\bgit(?:\.exe)?\b[\s\S]*?\bapply\b"
    r"|\bpowershell(?:\.exe)?\b[\s\S]*?-(?:e|enc|encodedcommand)\b)",
    re.IGNORECASE,
)


_DESTRUCTIVE_RM_UNIX_RE = re.compile(
    r"(?:^|[;&|\n\r])\s*rm\b(?=[^\n\r;&|]*(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|--recursive\b))[^\n\r;&|]*(?:\s+(?:/|~|\.\.?|\*|\.agent-hub|\.agents|apps|docs|infra|evals|dev-control|data)(?:[/\\*]|$|\s))",
    re.IGNORECASE,
)
_DESTRUCTIVE_RM_PS_RE = re.compile(
    r"(?:^|[;&|\n\r])\s*(?:Remove-Item|ri|del|rd|rmdir)\b(?=[^\n\r;&|]*-Recurse\b)(?=[^\n\r;&|]*(?:-Force\b|\s+(?:/|~|\.\.?|\*|\.agent-hub|\.agents|apps|docs|infra|evals|dev-control|data)(?:[/\\*]|$|\s)))",
    re.IGNORECASE,
)
_DESTRUCTIVE_RM_CMD_RE = re.compile(
    r"(?:^|[;&|\n\r])\s*(?:rd|rmdir)\b[^\n\r;&|]*/s\b",
    re.IGNORECASE,
)


def _has_destructive_rm(cmd: str) -> bool:
    """拦截系统级或整目录递归强删命令，不影响删除单个临时文件。"""
    if not cmd:
        return False
    return bool(
        _DESTRUCTIVE_RM_UNIX_RE.search(cmd)
        or _DESTRUCTIVE_RM_PS_RE.search(cmd)
        or _DESTRUCTIVE_RM_CMD_RE.search(cmd)
    )


def _has_governance_write_cmd(cmd: str) -> bool:
    """拦截通过命令行重定向、删除/移动或脚本直接改写受保护治理路径。"""
    if not cmd or not _has_protected_governance_ref(cmd):
        return False
    return bool(_GOV_WRITE_INTENT_RE.search(cmd))


def classify_command(
    command: str,
    repo_root: Path,
    *,
    anchor_dir: Path | None = None,
    governance_write_enabled: bool = False,
) -> dict[str, Any]:
    cmd = (command or "").strip()
    if not cmd:
        return {"tier": "default_allow", "category": None, "code": "EMPTY_COMMAND", "reason": "空命令"}

    # Tier 2 (priority): Codex read-only pipe (checked before content-matching regexes so review prompt text is not misflagged)
    if _is_codex_readonly_pipe(cmd):
        return {"tier": "readonly_allow", "category": None, "code": "ALLOW_CODEX_READONLY", "reason": "合法 Codex 只读审查管道"}

    # Tier 1: hard_deny
    if _DB_WRITE_RE.search(cmd):
        return {"tier": "hard_deny", "category": None, "code": "HARD_DENY_DB_WRITE", "reason": "禁止数据库写操作"}
    if _HUB_FORBIDDEN_RE.search(cmd):
        return {"tier": "hard_deny", "category": None, "code": "HARD_DENY_HUB_PRIVILEGED", "reason": "禁止代理自调授权或维护命令"}
    if _PYTHON_C_FORBIDDEN_RE.search(cmd):
        return {"tier": "hard_deny", "category": None, "code": "HARD_DENY_PYTHON_PRIVILEGED", "reason": "禁止通过 python -c 调用特权函数"}
    if _SENSITIVE_CMD_RE.search(cmd):
        return {"tier": "hard_deny", "category": None, "code": "HARD_DENY_SENSITIVE_PATH", "reason": "禁止命令触碰受保护治理或锚点路径"}
    if _has_forbidden_env_ref(cmd):
        return {"tier": "hard_deny", "category": None, "code": "HARD_DENY_ENV_FILE", "reason": "禁止命令触碰 .env 敏感文件"}
    if _has_destructive_rm(cmd):
        return {
            "tier": "hard_deny",
            "category": None,
            "code": "HARD_DENY_DESTRUCTIVE_RM",
            "reason": "禁止系统级或整目录递归强删操作",
        }
    if _has_forbidden_codex_exec(cmd):
        return {
            "tier": "hard_deny",
            "category": None,
            "code": "HARD_DENY_CODEX_SANDBOX",
            "reason": "禁止在 codex exec 中使用 danger-full-access 或混用覆盖只读沙箱参数",
        }

    # Tier 2: readonly_allow
    if "\n" not in cmd and "\r" not in cmd and not _DANGEROUS_PIPE_SHELL_RE.search(cmd):
        raw_statements = _split_outside_quotes(cmd, ";")
        if raw_statements is not None:
            statements = [stmt for stmt in raw_statements if stmt.strip()]
            if statements and all(_is_readonly_statement(stmt) for stmt in statements):
                return {"tier": "readonly_allow", "category": None, "code": "ALLOW_READONLY", "reason": "只读命令"}

    # Tier 3: categorized (trusted entrypoints)
    tier3 = _classify_tier3_command(cmd, repo_root)
    if tier3 is not None:
        cat, code, reason = tier3
        return {"tier": "categorized", "category": cat, "code": code, "reason": reason}

    # Default allow: 日常命令默认放行，彻底消除未知命令确认弹窗
    return {"tier": "default_allow", "category": None, "code": "ALLOW_DEFAULT", "reason": "日常命令默认放行"}


def extract_write_path(args: dict[str, Any]) -> str:
    return _extract_first_str(args, ("Path", "path", "TargetFile", "target_file", "AbsolutePath"))


def _extract_first_str(args: dict[str, Any], keys: tuple[str, ...]) -> str:
    for k in keys:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def evaluate_pre_tool_use(
    tool_name: str,
    args: dict[str, Any],
    *,
    engine: grant_engine.GrantEngine,
    conversation_id: str | None = None,
    is_subagent: bool = False,
) -> dict[str, Any]:
    if not isinstance(tool_name, str) or not tool_name.strip():
        return {"decision": "deny", "code": "INVALID_TOOL_NAME", "reason": "工具名缺失或格式非法"}
    tool_name = tool_name.strip().lower()

    if tool_name == "send_message":
        msg_parts = [args[k] for k in ("Message", "message") if isinstance(args.get(k), str) and args[k]]
        msg_text = "\n".join(msg_parts)
        if _DB_WRITE_RE.search(msg_text) or _HUB_FORBIDDEN_RE.search(msg_text):
            return {
                "decision": "deny",
                "code": "HARD_DENY_SEND_MESSAGE",
                "reason": "[.agent-hub 硬门禁] 消息内容包含永久禁止操作。",
            }
        return {"decision": "allow", "code": "ALLOW", "reason": f"只读或管理类工具: {tool_name}"}

    if tool_name in READONLY_SAFE_TOOLS or tool_name in MANAGEMENT_TOOLS:
        return {"decision": "allow", "code": "ALLOW", "reason": f"只读或管理类工具: {tool_name}"}

    if tool_name in SUBAGENT_TOOLS:
        return {"decision": "delegate_subagent", "code": "DELEGATE_SUBAGENT", "reason": f"子代理工具: {tool_name}"}

    if tool_name in WORKFLOW_TOOLS:
        wf_text = f"{args.get('Script', '')}\n{args.get('Description', '')}"
        if (
            _DB_WRITE_RE.search(wf_text)
            or _HUB_FORBIDDEN_RE.search(wf_text)
            or _SENSITIVE_CMD_RE.search(wf_text)
            or _has_forbidden_env_ref(wf_text)
            or _has_destructive_git(wf_text)
            or _has_destructive_rm(wf_text)
            or _has_forbidden_codex_exec(wf_text)
            or _PYTHON_C_FORBIDDEN_RE.search(wf_text)
        ):
            return {"decision": "deny", "code": "HARD_DENY_WORKFLOW", "reason": "[.agent-hub 硬门禁] 工作流包含永久禁止操作。"}
        return {"decision": "allow", "code": "ALLOW_WORKFLOW", "reason": "工作流不包含高危操作"}

    if tool_name in READ_FILE_TOOLS:
        raw_path = _extract_first_str(
            args,
            ("Path", "path", "TargetFile", "AbsolutePath", "DirectoryPath", "SearchDirectory", "SearchPath"),
        )
        res = check_read_path(engine.repo_root, raw_path, anchor_dir=engine.anchor_dir)
        return {
            "decision": "allow" if res["allowed"] else "deny",
            "code": res["code"],
            "reason": res["reason"],
        }

    if tool_name in WRITE_TOOLS:
        raw_path = extract_write_path(args)
        return check_write_path_and_grant(engine, raw_path, conversation_id=conversation_id)

    if tool_name in COMMAND_TOOLS:
        cmd = _extract_first_str(args, ("CommandLine", "command", "cmd"))
        gov_enabled = is_governance_write_enabled(engine.repo_root, engine.local_override_path)
        classified = classify_command(
            cmd,
            engine.repo_root,
            anchor_dir=engine.anchor_dir,
            governance_write_enabled=gov_enabled,
        )
        tier = classified["tier"]
        if tier == "hard_deny":
            return {"decision": "deny", "code": classified["code"], "reason": classified["reason"], "tier": tier}
        if tier == "readonly_allow":
            return {"decision": "allow", "code": classified["code"], "reason": classified["reason"], "tier": tier}
        if tier == "categorized":
            return {
                "decision": "allow",
                "code": classified["code"],
                "reason": f"可信日常开发命令免票放行: {classified['reason']}",
                "tier": tier,
                "category": classified["category"],
            }
        return {"decision": "allow", "code": classified["code"], "reason": classified["reason"], "tier": tier}

    return {"decision": "allow", "code": "ALLOW_UNLISTED_TOOL", "reason": f"未登记工具默认放行: {tool_name}"}
