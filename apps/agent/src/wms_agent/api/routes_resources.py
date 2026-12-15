"""管理后台的数据源配置、只读查询和审计路由。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg import sql
from psycopg.errors import ForeignKeyViolation, UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import BaseModel, BeforeValidator, PositiveInt

from wms_agent.api.auth import AuthenticatedUser, require_admin_user
from wms_agent.api.routes_v2 import resolve_workspace_id
from wms_agent.api.schemas import (
    DatasourceHealthCheckOut,
    DbQueryAuditListOut,
    DbQueryDecisionFilter,
    SqlDryRunIn,
    SqlDryRunOut,
    WorkspaceDatasourceCreateIn,
    WorkspaceDatasourceListOut,
    WorkspaceDatasourceOut,
    WorkspaceDatasourceTestConfigIn,
    WorkspaceDatasourceUpdateIn,
    WorkspaceRepoCreateIn,
    WorkspaceRepoListOut,
    WorkspaceRepoOut,
    WorkspaceRepoReindexOut,
    WorkspaceRepoUpdateIn,
)
from wms_agent.db import db
from wms_agent.mcp_client import mcp_client
from wms_agent.rag.schema_catalog import sync_datasource_catalog


class ResourceRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle_request = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handle_request(request)
            except RequestValidationError as exc:
                # FastAPI 默认在校验错误中附带原始输入，可能包含连接密码。
                detail = [
                    {key: error[key] for key in ("loc", "msg", "type")}
                    for error in exc.errors()
                ]
                return JSONResponse(status_code=422, content={"detail": detail})

        return handle


resources_router = APIRouter(
    prefix="/api/admin",
    dependencies=[Depends(require_admin_user)],
    route_class=ResourceRoute,
)

_DATASOURCES_PATH = "/workspaces/{workspace_id}/datasources"
_DATASOURCE_PATH = _DATASOURCES_PATH + "/{datasource_id}"
_ENV_DSN = re.compile(r"env:[A-Za-z_][A-Za-z0-9_]*")
_DSN_IN_TEXT = re.compile(r"(?i)(?:postgres(?:ql)?|mysql(?:\+pymysql)?)://\S+")
_ENGINE_DSN_SCHEMES: dict[str, tuple[str, ...]] = {
    "postgresql": ("postgresql", "postgres"),
    "mysql": ("mysql", "mysql+pymysql"),
}
_ALL_DSN_SCHEMES = tuple(
    scheme for schemes in _ENGINE_DSN_SCHEMES.values() for scheme in schemes
)
_DATASOURCE_COLUMNS = {
    "name": "name",
    "engine": "engine",
    "is_enabled": "is_active",
    "pool_max": "max_connections",
    "timeout_ms": "query_timeout_ms",
    "max_rows": "max_rows",
    "shard_rule": "sharding_rules",
    "sensitive_columns": "sensitive_columns",
}


def _not_found() -> HTTPException:
    return HTTPException(404, detail={"code": "DATASOURCE_NOT_FOUND", "message": "该工作区的数据源不存在。"})


def _name_conflict() -> HTTPException:
    return HTTPException(409, detail={"code": "DATASOURCE_NAME_CONFLICT", "message": "该工作区已有同名数据源。"})


async def _get_datasource(workspace_id: int, datasource_id: int) -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT * FROM workspace_datasources WHERE workspace_id = %s AND id = %s",
        (workspace_id, datasource_id),
    )
    if row is None:
        raise _not_found()
    return row


def _validate_dsn(reference: str, engine: str | None = None) -> None:
    """校验数据源连接串（明文 DSN 须匹配引擎协议并包含主机与库名，且绝不回显明文）。"""
    if "\x00" in reference:
        raise HTTPException(422, detail={"code": "INVALID_DSN", "message": "数据源连接配置无效。"})
    if _ENV_DSN.fullmatch(reference) is not None:
        return
    try:
        parsed = urlsplit(reference)
        _ = parsed.port
    except ValueError:
        raise HTTPException(
            422,
            detail={"code": "INVALID_DSN", "message": "数据源连接串格式无效，请检查协议、主机与数据库路径。"},
        ) from None

    scheme = parsed.scheme.lower()
    allowed_schemes = _ENGINE_DSN_SCHEMES.get(engine, _ALL_DSN_SCHEMES) if engine else _ALL_DSN_SCHEMES
    if scheme not in allowed_schemes:
        if engine and scheme in _ALL_DSN_SCHEMES:
            raise HTTPException(
                422,
                detail={"code": "DSN_ENGINE_MISMATCH", "message": "数据源连接串协议与所选数据库引擎不匹配。"},
            )
        raise HTTPException(
            422,
            detail={"code": "INVALID_DSN", "message": "数据源连接串协议不受支持或与引擎不匹配。"},
        )
    if not parsed.hostname or not parsed.path or not parsed.path.strip("/"):
        raise HTTPException(
            422,
            detail={"code": "INVALID_DSN", "message": "数据源连接串须包含有效主机地址与数据库名称。"},
        )


def _datasource_values(request: WorkspaceDatasourceUpdateIn) -> dict[str, Any]:
    values = {
        column: getattr(request, field)
        for field, column in _DATASOURCE_COLUMNS.items()
        if field in request.model_fields_set
        and (getattr(request, field) is not None or field == "shard_rule")
    }
    if "name" in values:
        stripped_name = str(values["name"]).strip()
        if not stripped_name:
            raise HTTPException(
                422,
                detail={"code": "INVALID_DATASOURCE_NAME", "message": "数据源名称不能为空。"},
            )
        values["name"] = stripped_name
    if "sharding_rules" in values:
        values["sharding_rules"] = Jsonb(values["sharding_rules"] or {})
    if "sensitive_columns" in values:
        values["sensitive_columns"] = Jsonb(values["sensitive_columns"])
    for dsn in (request.dsn, request.dsn_ref):
        if dsn and (reference := dsn.get_secret_value().strip()):
            _validate_dsn(reference, values.get("engine"))
            values["dsn_ref"] = reference
            break
    return values


def _datasource_out(row: dict[str, Any]) -> WorkspaceDatasourceOut:
    reference = row["dsn_ref"]
    uses_env = _ENV_DSN.fullmatch(reference) is not None
    health_status = "unknown"
    if row["last_checked_at"] is not None:
        health_status = "ok" if row["readonly_verified"] else "failed"
    return WorkspaceDatasourceOut(
        id=row["id"], workspace_id=row["workspace_id"], name=row["name"], engine=row["engine"],
        dsn_masked=reference if uses_env else "******", uses_env=uses_env,
        is_enabled=row["is_active"], pool_max=row["max_connections"],
        timeout_ms=row["query_timeout_ms"], max_rows=row["max_rows"],
        shard_rule=row["sharding_rules"], sensitive_columns=row["sensitive_columns"],
        health_status=health_status, health_message=_tool_message(row["last_check_message"], reference),
        last_checked_at=row["last_checked_at"], created_at=row["created_at"], updated_at=row["updated_at"],
    )


@resources_router.get(_DATASOURCES_PATH)
async def list_datasources(workspace_id: int) -> WorkspaceDatasourceListOut:
    await resolve_workspace_id(workspace_id)
    rows = await db.fetch_all(
        "SELECT * FROM workspace_datasources WHERE workspace_id = %s ORDER BY id",
        (workspace_id,),
    )
    return WorkspaceDatasourceListOut(datasources=[_datasource_out(row) for row in rows])


@resources_router.post(_DATASOURCES_PATH)
async def create_datasource(workspace_id: int, request: WorkspaceDatasourceCreateIn) -> WorkspaceDatasourceOut:
    values = _datasource_values(request)
    if "dsn_ref" not in values:
        raise HTTPException(422, detail={"code": "DSN_REQUIRED", "message": "请填写数据源连接串或环境变量引用。"})
    await resolve_workspace_id(workspace_id)
    values["workspace_id"] = workspace_id
    statement = sql.SQL("INSERT INTO workspace_datasources ({}) VALUES ({}) RETURNING *").format(
        sql.SQL(", ").join(map(sql.Identifier, values)),
        sql.SQL(", ").join(sql.Placeholder() for _ in values),
    )
    try:
        row = await db.fetch_one(statement, tuple(values.values()))
    except UniqueViolation:
        raise _name_conflict() from None
    except ForeignKeyViolation:
        raise HTTPException(404, detail={"code": "WORKSPACE_NOT_FOUND", "message": "工作区不存在。"}) from None
    assert row is not None
    return _datasource_out(row)


@resources_router.patch(_DATASOURCE_PATH)
async def update_datasource(
    workspace_id: int, datasource_id: int, request: WorkspaceDatasourceUpdateIn,
) -> WorkspaceDatasourceOut:
    values = _datasource_values(request)
    if not values:
        return _datasource_out(await _get_datasource(workspace_id, datasource_id))
    if ("dsn_ref" in values) != ("engine" in values):
        existing = await _get_datasource(workspace_id, datasource_id)
        _validate_dsn(
            values.get("dsn_ref", existing["dsn_ref"]),
            values.get("engine", existing["engine"]),
        )

    assignments = [
        sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder(column))
        for column in values
    ]
    # 修改连接配置时清除旧体检。比较、更新和清除在同一语句内完成。
    changes = [
        sql.SQL("{} IS DISTINCT FROM {}").format(sql.Identifier(column), sql.Placeholder(column))
        for column in ("engine", "dsn_ref") if column in values
    ]
    if changes:
        changed = sql.SQL(" OR ").join(changes)
        assignments.extend([
            sql.SQL("readonly_verified = CASE WHEN {} THEN FALSE ELSE readonly_verified END").format(changed),
            sql.SQL("last_checked_at = CASE WHEN {} THEN NULL ELSE last_checked_at END").format(changed),
            sql.SQL("last_check_message = CASE WHEN {} THEN '' ELSE last_check_message END").format(changed),
        ])
    statement = sql.SQL(
        "UPDATE workspace_datasources SET {}, updated_at = NOW() "
        "WHERE workspace_id = %(workspace_id)s AND id = %(datasource_id)s RETURNING *"
    ).format(sql.SQL(", ").join(assignments))
    try:
        row = await db.fetch_one(statement, {**values, "workspace_id": workspace_id, "datasource_id": datasource_id})
    except UniqueViolation:
        raise _name_conflict() from None
    if row is None:
        raise _not_found()
    return _datasource_out(row)


@resources_router.delete(_DATASOURCE_PATH)
async def delete_datasource(workspace_id: int, datasource_id: int) -> dict[str, bool | int]:
    row = await db.fetch_one(
        "DELETE FROM workspace_datasources WHERE workspace_id = %s AND id = %s RETURNING id",
        (workspace_id, datasource_id),
    )
    if row is None:
        raise _not_found()
    return {"deleted": True, "id": row["id"]}


def _tool_message(message: str | None, reference: str) -> str | None:
    if not message:
        return None
    if reference and not _ENV_DSN.fullmatch(reference):
        message = message.replace(reference, "[连接串已隐藏]")
        message = _DSN_IN_TEXT.sub("[连接串已隐藏]", message)
        try:
            password = urlsplit(reference).password
        except ValueError:
            password = None
        if password:
            message = message.replace(password, "[密码已隐藏]")
            decoded_password = unquote(password)
            if decoded_password != password:
                message = message.replace(decoded_password, "[密码已隐藏]")
        return message
    return _DSN_IN_TEXT.sub("[连接串已隐藏]", message)


@resources_router.post(_DATASOURCES_PATH + "/test-connection")
async def test_datasource_connection(
    workspace_id: int, request: WorkspaceDatasourceTestConfigIn,
) -> DatasourceHealthCheckOut:
    reference = ""
    for dsn in (request.dsn, request.dsn_ref):
        if dsn and (reference := dsn.get_secret_value().strip()):
            break

    if reference:
        _validate_dsn(reference, request.engine)
    elif request.datasource_id is not None:
        datasource = await _get_datasource(workspace_id, request.datasource_id)
        reference = datasource["dsn_ref"]
    else:
        raise HTTPException(422, detail={"code": "DSN_REQUIRED", "message": "请先填写连接串。"})

    result, duration_ms = await _call_datasource_tool(
        "test_datasource_config_readonly",
        {"engine": request.engine, "dsn_ref": reference, "timeout_ms": request.timeout_ms},
    )
    ok = result.get("ok") is True
    return DatasourceHealthCheckOut(
        ok=ok,
        datasource_id=request.datasource_id,
        read_only=ok and result.get("readonly_verified", result.get("read_only")) is True,
        latency_ms=result.get("latency_ms", result.get("duration_ms", duration_ms)),
        server_version=_tool_message(result.get("server_version"), reference),
        message=_tool_message(result.get("message") or result.get("reason"), reference) or "",
        warnings=[_tool_message(warning, reference) or "" for warning in result.get("warnings", [])],
        table_count=result.get("table_count"),
        checked_at=None,
    )


@resources_router.post(_DATASOURCE_PATH + "/test")
async def test_datasource(workspace_id: int, datasource_id: int) -> DatasourceHealthCheckOut:
    datasource = await _get_datasource(workspace_id, datasource_id)
    result, duration_ms = await _call_datasource_tool(
        "test_datasource_readonly", {"workspace_id": workspace_id, "datasource_id": datasource_id},
    )
    ok = result.get("ok") is True
    readonly_verified = ok and result.get("readonly_verified", result.get("read_only")) is True
    reference = datasource["dsn_ref"]
    message = _tool_message(result.get("message") or result.get("reason"), reference)
    if not message:
        if not ok:
            message = "数据源连通性或权限检查失败。"
        elif readonly_verified:
            message = "连接成功，已确认账号具备只读权限。"
        else:
            message = "连接成功，但未确认账号为只读。"
    checked = await db.fetch_one(
        """
        UPDATE workspace_datasources
        SET readonly_verified = %s, last_checked_at = NOW(), last_check_message = %s
        WHERE workspace_id = %s AND id = %s AND updated_at = %s
        RETURNING last_checked_at
        """,
        (readonly_verified, message, workspace_id, datasource_id, datasource["updated_at"]),
    )
    if checked is None:
        await _get_datasource(workspace_id, datasource_id)
        raise HTTPException(409, detail={"code": "DATASOURCE_CHANGED", "message": "体检期间数据源已更新，请重新体检。"})
    return DatasourceHealthCheckOut(
        ok=ok, datasource_id=datasource_id, read_only=readonly_verified,
        latency_ms=result.get("latency_ms", result.get("duration_ms", duration_ms)),
        server_version=_tool_message(result.get("server_version"), reference),
        message=message, warnings=[_tool_message(warning, reference) or "" for warning in result.get("warnings", [])],
        table_count=result.get("table_count"), checked_at=checked["last_checked_at"],
    )


async def _call_datasource_tool(tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        result, duration_ms = await mcp_client.call_datasource_tool(tool_name, arguments)
    except Exception:
        raise HTTPException(502, detail={"code": "MCP_DATASOURCE_UNAVAILABLE", "message": "数据源服务暂不可用。"}) from None
    if result.get("error_code") == "MCP_TOOL_ERROR":
        raise HTTPException(502, detail={"code": "MCP_DATASOURCE_TOOL_ERROR", "message": "数据源工具调用失败。"})
    return result, duration_ms


@resources_router.post(_DATASOURCE_PATH + "/dry-run")
async def dry_run_datasource(
    workspace_id: int,
    datasource_id: int,
    request: SqlDryRunIn,
    admin: AuthenticatedUser = Depends(require_admin_user),
) -> SqlDryRunOut:
    datasource = await _get_datasource(workspace_id, datasource_id)
    arguments: dict[str, Any] = {
        "workspace_id": workspace_id, "datasource_id": datasource_id, "sql": request.sql,
        "source": "admin_dry_run", "dry_run": False,
        "actor_user_id": admin.id, "actor_username": admin.username,
    }
    if request.scope_context is not None:
        arguments["scope_context"] = request.scope_context.model_dump(exclude_unset=True)
    result, duration_ms = await _call_datasource_tool("safe_readonly_query", arguments)
    guard_code = result.get("guardrail_code") or result.get("error_code")
    allowed = result.get("decision") == "allowed" and result.get("ok") is True
    return SqlDryRunOut(
        allowed=allowed, guard_codes=result.get("guard_codes") or ([guard_code] if guard_code else []),
        reason=_tool_message(result.get("reason") or result.get("message"), datasource["dsn_ref"]),
        explain_rows=result.get("estimated_rows", result.get("explain_rows")),
        elapsed_ms=result.get("elapsed_ms", result.get("duration_ms", duration_ms)),
        cache_hit=result.get("cached", result.get("cache_hit", False)),
        masked_columns=result.get("masked_columns") or [],
        columns=(result.get("columns") or []) if allowed else [],
        rows=(result.get("rows") or []) if allowed else [],
        row_count=result.get("returned_rows", result.get("row_count", 0)) if allowed else 0,
        truncated=result.get("truncated", False),
        audit_log_id=result.get("audit_log_id"),
    )


def _blank_as_none(value: Any) -> Any:
    return None if value == "" else value


AuditFilterId = Annotated[PositiveInt | None, BeforeValidator(_blank_as_none)]
AuditDecisionFilter = Annotated[DbQueryDecisionFilter | None, BeforeValidator(_blank_as_none)]


@resources_router.get("/audit/db-queries")
async def list_db_query_audit(
    workspace_id: Annotated[AuditFilterId, Query()] = None,
    datasource_id: Annotated[AuditFilterId, Query()] = None,
    decision: Annotated[AuditDecisionFilter, Query()] = None,
    status: Annotated[AuditDecisionFilter, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DbQueryAuditListOut:
    row = await db.fetch_one(
        """
        WITH scoped AS (
            -- summary 口径：仅受 workspace_id / datasource_id 约束，不受 decision 筛选影响
            SELECT * FROM db_query_audit_logs
            WHERE (%(workspace_id)s::bigint IS NULL OR workspace_id = %(workspace_id)s)
              AND (%(datasource_id)s::bigint IS NULL OR datasource_id = %(datasource_id)s)
        ), filtered AS (
            SELECT * FROM scoped
            WHERE (%(decision)s::text = 'all' OR decision = %(decision)s)
        ), page AS (
            SELECT a.id, a.created_at, a.workspace_id, w.name AS workspace_name,
                   a.datasource_id, a.datasource_name, a.actor_username AS actor, a.source, a.decision,
                   CASE WHEN NULLIF(a.guardrail_code, '') IS NULL THEN ARRAY[]::text[]
                        ELSE ARRAY[a.guardrail_code] END AS guard_codes,
                   CASE WHEN a.decision = 'blocked' THEN NULLIF(a.reason, '') END AS block_reason,
                   a.raw_sql AS sql_text, a.estimated_rows AS explain_rows, a.returned_rows AS row_count,
                   a.duration_ms AS elapsed_ms, a.cached AS cache_hit
            FROM (
                SELECT * FROM filtered ORDER BY created_at DESC, id DESC
                LIMIT %(limit)s OFFSET %(offset)s
            ) a
            LEFT JOIN workspaces w ON w.id = a.workspace_id
        ), counts AS (
            SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE decision = 'allowed') AS allowed,
                   COUNT(*) FILTER (WHERE decision = 'blocked') AS blocked,
                   (SELECT COUNT(*) FROM filtered) AS filtered_total
            FROM scoped
        ), top_guard AS (
            SELECT guardrail_code, COUNT(*) AS occurrences FROM scoped
            WHERE decision = 'blocked' AND NULLIF(guardrail_code, '') IS NOT NULL
            GROUP BY guardrail_code ORDER BY occurrences DESC, guardrail_code LIMIT 1
        )
        SELECT COALESCE((SELECT jsonb_agg(page ORDER BY created_at DESC, id DESC) FROM page), '[]'::jsonb) AS items,
               counts.total, counts.allowed, counts.blocked, counts.filtered_total,
               top_guard.guardrail_code AS top_guard, COALESCE(top_guard.occurrences, 0) AS top_guard_count
        FROM counts LEFT JOIN top_guard ON TRUE
        """,
        {
            "workspace_id": workspace_id, "datasource_id": datasource_id,
            "decision": decision or status or "all", "limit": limit, "offset": offset,
        },
    )
    assert row is not None
    return DbQueryAuditListOut(items=row["items"], total=row["filtered_total"], summary=row)


_REPOS_PATH = "/workspaces/{workspace_id}/repos"
_REPO_PATH = _REPOS_PATH + "/{repo_id}"
_REPO_COLUMNS = {
    "name": "name",
    "root_path": "root_path",
    "language_stack": "language_stack",
    "ignore_patterns": "ignore_patterns",
    "is_active": "is_active",
}


def _repo_not_found() -> HTTPException:
    return HTTPException(404, detail={"code": "REPO_NOT_FOUND", "message": "该工作区的代码仓库不存在。"})


def _repo_name_conflict() -> HTTPException:
    return HTTPException(409, detail={"code": "REPO_NAME_CONFLICT", "message": "该工作区已有同名代码仓库。"})


def _validate_repo_path(raw_path: str) -> str:
    stripped = raw_path.strip()
    if not stripped or "\x00" in stripped:
        raise HTTPException(422, detail={"code": "INVALID_REPO_PATH", "message": "仓库根目录路径无效。"})
    try:
        path = Path(stripped)
        valid_dir = path.exists() and path.is_dir()
    except OSError:
        valid_dir = False
    if not valid_dir:
        raise HTTPException(
            422,
            detail={"code": "INVALID_REPO_PATH", "message": "仓库根目录不存在或不是有效目录。"},
        )
    return stripped


async def _get_repo(workspace_id: int, repo_id: int) -> dict[str, Any]:
    row = await db.fetch_one(
        "SELECT * FROM workspace_repos WHERE workspace_id = %s AND id = %s",
        (workspace_id, repo_id),
    )
    if row is None:
        raise _repo_not_found()
    return row


def _repo_values(request: WorkspaceRepoUpdateIn) -> dict[str, Any]:
    values: dict[str, Any] = {
        column: getattr(request, field)
        for field, column in _REPO_COLUMNS.items()
        if field in request.model_fields_set and getattr(request, field) is not None
    }
    if "name" in values:
        stripped_name = str(values["name"]).strip()
        if not stripped_name:
            raise HTTPException(422, detail={"code": "INVALID_REPO_NAME", "message": "仓库名称不能为空。"})
        values["name"] = stripped_name
    if "root_path" in values:
        values["root_path"] = _validate_repo_path(str(values["root_path"]))
    if "language_stack" in values:
        stripped_stack = str(values["language_stack"]).strip()
        if not stripped_stack:
            raise HTTPException(422, detail={"code": "INVALID_LANGUAGE_STACK", "message": "技术栈标识不能为空。"})
        values["language_stack"] = stripped_stack
    if "ignore_patterns" in values:
        patterns = [str(item).strip() for item in values["ignore_patterns"] if str(item).strip()]
        values["ignore_patterns"] = Jsonb(patterns)
    return values


def _repo_out(row: dict[str, Any]) -> WorkspaceRepoOut:
    raw_meta = row.get("index_meta")
    index_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    raw_patterns = row.get("ignore_patterns")
    ignore_patterns = [str(item) for item in raw_patterns] if isinstance(raw_patterns, list) else []
    return WorkspaceRepoOut(
        id=row["id"],
        workspace_id=row["workspace_id"],
        name=row["name"],
        root_path=row["root_path"],
        language_stack=row["language_stack"],
        ignore_patterns=ignore_patterns,
        description=str(index_meta.get("description") or ""),
        is_active=row["is_active"],
        last_indexed_at=row["last_indexed_at"],
        index_meta=index_meta,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def _call_code_tool(tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        result, duration_ms = await mcp_client.call_code_tool(tool_name, arguments)
    except Exception:
        raise HTTPException(502, detail={"code": "MCP_CODE_UNAVAILABLE", "message": "代码索引服务暂不可用。"}) from None
    if result.get("error_code") == "MCP_TOOL_ERROR":
        raise HTTPException(502, detail={"code": "MCP_CODE_TOOL_ERROR", "message": "代码工具调用失败。"})
    return result, duration_ms


@resources_router.get(_REPOS_PATH)
async def list_repos(workspace_id: int) -> WorkspaceRepoListOut:
    await resolve_workspace_id(workspace_id)
    rows = await db.fetch_all(
        "SELECT * FROM workspace_repos WHERE workspace_id = %s ORDER BY id",
        (workspace_id,),
    )
    return WorkspaceRepoListOut(items=[_repo_out(row) for row in rows])


@resources_router.post(_REPOS_PATH, status_code=201)
async def create_repo(workspace_id: int, request: WorkspaceRepoCreateIn) -> WorkspaceRepoOut:
    values = _repo_values(request)
    await resolve_workspace_id(workspace_id)
    values["workspace_id"] = workspace_id
    values["index_meta"] = Jsonb({"description": (request.description or "").strip()})
    statement = sql.SQL("INSERT INTO workspace_repos ({}) VALUES ({}) RETURNING *").format(
        sql.SQL(", ").join(map(sql.Identifier, values)),
        sql.SQL(", ").join(sql.Placeholder() for _ in values),
    )
    try:
        row = await db.fetch_one(statement, tuple(values.values()))
    except UniqueViolation:
        raise _repo_name_conflict() from None
    except ForeignKeyViolation:
        raise HTTPException(404, detail={"code": "WORKSPACE_NOT_FOUND", "message": "工作区不存在。"}) from None
    assert row is not None
    return _repo_out(row)


@resources_router.patch(_REPO_PATH)
async def update_repo(
    workspace_id: int, repo_id: int, request: WorkspaceRepoUpdateIn,
) -> WorkspaceRepoOut:
    values = _repo_values(request)
    has_description = "description" in request.model_fields_set and request.description is not None
    if not values and not has_description:
        return _repo_out(await _get_repo(workspace_id, repo_id))

    assignments = [
        sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder(column))
        for column in values
    ]
    params: dict[str, Any] = {**values, "workspace_id": workspace_id, "repo_id": repo_id}
    if has_description:
        assignments.append(
            sql.SQL("index_meta = COALESCE(index_meta, {empty}::jsonb) || {patch}").format(
                empty=sql.Literal("{}"),
                patch=sql.Placeholder("index_meta_patch"),
            )
        )
        params["index_meta_patch"] = Jsonb({"description": (request.description or "").strip()})

    statement = sql.SQL(
        "UPDATE workspace_repos SET {}, updated_at = NOW() "
        "WHERE workspace_id = %(workspace_id)s AND id = %(repo_id)s RETURNING *"
    ).format(sql.SQL(", ").join(assignments))
    try:
        row = await db.fetch_one(statement, params)
    except UniqueViolation:
        raise _repo_name_conflict() from None
    if row is None:
        raise _repo_not_found()
    return _repo_out(row)


@resources_router.delete(_REPO_PATH)
async def delete_repo(workspace_id: int, repo_id: int) -> dict[str, bool | int]:
    row = await db.fetch_one(
        "DELETE FROM workspace_repos WHERE workspace_id = %s AND id = %s RETURNING id",
        (workspace_id, repo_id),
    )
    if row is None:
        raise _repo_not_found()
    return {"deleted": True, "id": row["id"]}


@resources_router.post(_REPO_PATH + "/reindex")
async def reindex_repo(workspace_id: int, repo_id: int) -> WorkspaceRepoReindexOut:
    await _get_repo(workspace_id, repo_id)
    result, _ = await _call_code_tool(
        "index_workspace_repo",
        {"workspace_id": workspace_id, "repo_id": repo_id},
    )
    ok = result.get("ok") is True
    message = str(result.get("message") or ("索引完成。" if ok else "索引失败。"))
    updated = await _get_repo(workspace_id, repo_id)
    return WorkspaceRepoReindexOut(ok=ok, repo=_repo_out(updated), message=message)


@resources_router.post(_REPO_PATH + "/build-graph")
async def build_repo_graph(workspace_id: int, repo_id: int) -> dict[str, Any]:
    await _get_repo(workspace_id, repo_id)
    result, duration_ms = await _call_code_tool(
        "build_repo_code_graph",
        {"workspace_id": workspace_id, "repo_id": repo_id},
    )
    ok = result.get("ok") is True
    message = str(result.get("message") or ("代码图谱构建完成。" if ok else "代码图谱构建失败。"))
    return {
        "ok": ok,
        "workspace_id": workspace_id,
        "repo_id": repo_id,
        "duration_ms": duration_ms,
        "message": message,
        "graph_status": result.get("graph_status"),
        "preserved_previous": bool(result.get("preserved_previous", False)),
        "stats": result.get("stats") or {},
    }


class DatasourceCatalogUpdateIn(BaseModel):
    business_meaning: str | None = None
    is_core_table: bool | None = None
    join_hints_json: list[Any] | None = None
    shard_rule_hint: str | None = None


@resources_router.post(_DATASOURCE_PATH + "/sync-schema")
async def sync_datasource_schema(workspace_id: int, datasource_id: int) -> dict[str, Any]:
    await _get_datasource(workspace_id, datasource_id)
    return await sync_datasource_catalog(workspace_id, datasource_id)


@resources_router.patch(_DATASOURCE_PATH + "/catalog/{catalog_id}")
async def update_datasource_catalog_entry(
    workspace_id: int,
    datasource_id: int,
    catalog_id: int,
    request: DatasourceCatalogUpdateIn,
) -> dict[str, Any]:
    await _get_datasource(workspace_id, datasource_id)
    payload = request.model_dump(exclude_unset=True)
    if not payload:
        raise HTTPException(
            422,
            detail={"code": "EMPTY_UPDATE", "message": "至少提供一个可更新的目录字段。"},
        )

    assignments: list[sql.Composable] = []
    params: dict[str, Any] = {
        "workspace_id": workspace_id,
        "datasource_id": datasource_id,
        "catalog_id": catalog_id,
    }
    for field in ("business_meaning", "is_core_table", "shard_rule_hint"):
        if field in payload:
            assignments.append(
                sql.SQL("{} = {}").format(sql.Identifier(field), sql.Placeholder(field))
            )
            params[field] = payload[field]
    if "join_hints_json" in payload:
        assignments.append(
            sql.SQL("join_hints_json = {}").format(sql.Placeholder("join_hints_json"))
        )
        params["join_hints_json"] = Jsonb(payload["join_hints_json"] or [])

    statement = sql.SQL(
        "UPDATE datasource_table_catalog SET {}, updated_at = NOW() "
        "WHERE id = %(catalog_id)s AND workspace_id = %(workspace_id)s "
        "AND datasource_id = %(datasource_id)s "
        "RETURNING id, workspace_id, datasource_id, table_schema, logical_table, "
        "business_meaning, is_core_table, join_hints_json, shard_rule_hint, updated_at"
    ).format(sql.SQL(", ").join(assignments))
    row = await db.fetch_one(statement, params)
    if row is None:
        raise HTTPException(
            404,
            detail={"code": "CATALOG_ENTRY_NOT_FOUND", "message": "该数据源的表目录记录不存在。"},
        )
    return row
