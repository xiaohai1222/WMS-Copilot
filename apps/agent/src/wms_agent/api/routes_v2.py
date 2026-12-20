"""V2.1 认证、工作区、私密会话管理与独立 /api/admin/** 后台管理路由（含 Phase 2.1 安全加固）。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import Connection
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field, field_validator

from wms_agent.api.auth import (
    ACCESS_TOKEN_COOKIE_NAME,
    AuthenticatedUser,
    normalize_data_scope,
    normalize_tenants,
    require_admin_user,
    require_chat_user,
    require_current_user,
    row_to_authenticated_user,
    try_resolve_user_without_raising,
)
from wms_agent.api.schemas import (
    AdminCreateUserRequest,
    AdminCreateWorkspaceRequest,
    AdminUpdateKbDocRequest,
    AdminUpdateSettingsRequest,
    AdminUpdateUserRequest,
    AdminUpdateWorkspaceRequest,
    ChatGroupCreateRequest,
    ChatGroupUpdateRequest,
    LoginRequest,
    RegisterRequest,
    ThreadUpdateRequest,
)
from wms_agent.config import settings
from wms_agent.db import db, serialize_row
from wms_agent.graph.nodes import close_llm_http_client
from wms_agent.rag.ingest import ingest_directory
from wms_agent.rag.kb_safety import (
    MAX_KB_DOC_BYTES,
    KbFileSecurityError,
    list_safe_kb_markdown_files,
    resolve_safe_kb_path,
)
from wms_agent.rag.retriever import retriever
from wms_agent.runtime_settings import (
    build_public_settings_view,
    persist_runtime_settings,
)
from wms_agent.security import (
    create_access_token,
    hash_password,
    is_production_mode,
    verify_password,
)

router = APIRouter()

_H1_TITLE_RE = re.compile(r"^#\s+(.+?)\s*$")


# ============================================================
# 通用序列化与数据库辅助函数（供 app.py 共享调用）
# ============================================================


def serialize_workspace(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "slug": str(row["slug"]),
        "name": str(row["name"]),
        "description": str(row.get("description") or ""),
        "is_default": bool(row.get("is_default", False)),
        "repo_count": int(row.get("repo_count", 0) or 0),
        "datasource_count": int(row.get("datasource_count", 0) or 0),
        "created_at": str(row.get("created_at") or ""),
    }


def serialize_chat_group(row: dict[str, Any]) -> dict[str, Any]:
    normalized = serialize_row(row) or {}
    return {
        "id": int(normalized["id"]),
        "workspace_id": int(normalized["workspace_id"]),
        "name": str(normalized["name"]),
        "sort_order": int(normalized.get("sort_order", 0) or 0),
        "created_at": str(normalized.get("created_at") or ""),
        "updated_at": str(normalized.get("updated_at") or ""),
    }


def serialize_thread_meta(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "thread_id": str(row["thread_id"]),
        "workspace_id": int(row["workspace_id"]),
        "group_id": int(row["group_id"]) if row.get("group_id") is not None else None,
        "title": str(row.get("title") or "新对话"),
        "is_pinned": bool(row.get("is_pinned", False)),
        "is_archived": bool(row.get("is_archived", False)),
        "last_message_preview": str(row.get("last_message_preview") or ""),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


async def list_all_workspaces() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT w.id, w.slug, w.name, w.description, w.is_default, w.created_at,
               COALESCE(r.total, 0) AS repo_count, COALESCE(d.total, 0) AS datasource_count,
               COALESCE(r.active, FALSE) OR COALESCE(d.active, FALSE) AS has_real_sources
        FROM workspaces w
        LEFT JOIN (SELECT workspace_id, COUNT(*) AS total, BOOL_OR(is_active) AS active
                   FROM workspace_repos GROUP BY workspace_id) r
            ON r.workspace_id = w.id
        LEFT JOIN (SELECT workspace_id, COUNT(*) AS total, BOOL_OR(is_active) AS active
                   FROM workspace_datasources GROUP BY workspace_id) d
            ON d.workspace_id = w.id
        ORDER BY w.is_default DESC, w.id ASC
        """
    )
    return [{**serialize_workspace(r), "has_real_sources": r["has_real_sources"]} for r in rows]


async def resolve_workspace_id(requested_workspace_id: int | None) -> int:
    """解析合法工作区 ID：指定时核验存在，否则回落到默认工作区。"""
    if requested_workspace_id is not None:
        row = await db.fetch_one(
            "SELECT id FROM workspaces WHERE id = %s LIMIT 1",
            (requested_workspace_id,),
        )
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "WORKSPACE_NOT_FOUND", "message": f"工作区 [{requested_workspace_id}] 不存在。"},
            )
        return int(row["id"])

    row = await db.fetch_one(
        """
        SELECT id FROM workspaces
        ORDER BY is_default DESC, id ASC
        LIMIT 1
        """
    )
    if row is None:
        raise HTTPException(
            status_code=500,
            detail={"code": "NO_WORKSPACE", "message": "系统尚未初始化任何工作区，请先执行数据库迁移。"},
        )
    return int(row["id"])


async def fetch_thread_record(thread_id: str) -> dict[str, Any] | None:
    return await db.fetch_one(
        """
        SELECT thread_id, user_id, owner_operator_id, workspace_id, group_id, title,
               is_pinned, is_archived, is_deleted, last_message_preview,
               created_at, updated_at
        FROM chat_threads
        WHERE thread_id = %s
        LIMIT 1
        """,
        (thread_id,),
    )


async def checkpoint_exists_for_thread(thread_id: str) -> bool:
    """检测 LangGraph Checkpointer 表中是否已存在该 thread_id 的历史检查点。"""
    try:
        row = await db.fetch_one(
            "SELECT 1 AS ok FROM checkpoints WHERE thread_id = %s LIMIT 1",
            (thread_id,),
        )
        return row is not None
    except Exception:
        # 尚未建 checkpoints 表时返回 False
        return False


async def ensure_thread_access(
    thread_id: str,
    *,
    current_user_id: int | None,
    require_exists: bool = False,
    allow_deleted: bool = False,
    forbid_unowned_for_logged_in: bool = True,
) -> dict[str, Any] | None:
    """强 IDOR 与历史会话隔离校验：
    1. 若会话已有归属人 user_id，调用者必须为本人，否则一律 403；
    2. 若调用者为已登录用户，且会话记录为 user_id IS NULL（无归属历史会话），一律 403；
    3. 若会话已软删除且未允许访问，返回 404。
    """
    row = await fetch_thread_record(thread_id)
    if row is None:
        if require_exists:
            raise HTTPException(
                status_code=404,
                detail={"code": "THREAD_NOT_FOUND", "message": f"会话 [{thread_id}] 不存在。"},
            )
        return None

    owner_uid = row.get("user_id")
    if owner_uid is not None:
        if current_user_id is None or int(owner_uid) != int(current_user_id):
            raise HTTPException(
                status_code=403,
                detail={"code": "THREAD_FORBIDDEN", "message": "无权访问或操作他人私密会话。"},
            )
    elif current_user_id is not None and forbid_unowned_for_logged_in:
        raise HTTPException(
            status_code=403,
            detail={"code": "UNOWNED_THREAD_FORBIDDEN", "message": "无权访问或接管无归属历史会话。"},
        )

    if bool(row.get("is_deleted")) and not allow_deleted:
        raise HTTPException(
            status_code=404,
            detail={"code": "THREAD_DELETED", "message": f"会话 [{thread_id}] 已删除。"},
        )
    return row


def _build_thread_title(message: str) -> str:
    cleaned = " ".join((message or "").split())
    return cleaned[:28] if cleaned else "新对话"


def _build_message_preview(text: str) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[:120]


async def claim_or_update_user_thread(
    *,
    thread_id: str,
    user_id: int,
    owner_operator_id: str,
    requested_workspace_id: int | None,
    message: str,
) -> dict[str, Any]:
    """原子认领或续聊登录用户会话（彻底消除 P0-02 首次创建竞态 + P1-08 工作区一致性校验 + P0-01 历史 Checkpointer 抢占）。"""
    # 1. 若尚未在 chat_threads 登记但 Checkpointer 已有历史记录，禁止登录用户抢占历史无归属会话
    existing = await fetch_thread_record(thread_id)
    if existing is None:
        if await checkpoint_exists_for_thread(thread_id):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "UNOWNED_THREAD_FORBIDDEN",
                    "message": "该会话 ID 属于无归属历史会话，禁止接管或续聊。",
                },
            )
        target_ws_id = await resolve_workspace_id(requested_workspace_id)
    else:
        # 显式传入 workspace_id 时先校验目标工作区存在，未传入时沿用本人既有会话的工作区
        if requested_workspace_id is not None:
            target_ws_id = await resolve_workspace_id(requested_workspace_id)
        elif existing.get("user_id") is not None and int(existing["user_id"]) == int(user_id):
            target_ws_id = int(existing["workspace_id"])
        else:
            target_ws_id = await resolve_workspace_id(None)

    title = _build_thread_title(message)
    preview = _build_message_preview(message)

    def _atomic_claim_tx(conn: Connection[Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with conn.cursor() as cur:
            # 原子认领/续聊：仅当同用户、未软删、同工作区才允许 CONFLICT UPDATE
            cur.execute(
                """
                INSERT INTO chat_threads (
                    thread_id, user_id, owner_operator_id, workspace_id,
                    title, last_message_preview, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, NOW(), NOW())
                ON CONFLICT (thread_id) DO UPDATE SET
                    last_message_preview = EXCLUDED.last_message_preview,
                    title = CASE
                        WHEN chat_threads.title = '' OR chat_threads.title = '新对话'
                        THEN EXCLUDED.title
                        ELSE chat_threads.title
                    END,
                    updated_at = NOW()
                WHERE chat_threads.user_id = EXCLUDED.user_id
                  AND chat_threads.is_deleted = FALSE
                  AND chat_threads.workspace_id = EXCLUDED.workspace_id
                RETURNING thread_id, user_id, owner_operator_id, workspace_id, group_id, title,
                          is_pinned, is_archived, is_deleted, last_message_preview,
                          created_at, updated_at
                """,
                (thread_id, user_id, owner_operator_id, target_ws_id, title, preview),
            )
            claimed = cur.fetchone()
            if claimed is not None:
                return dict(claimed), None

            # 未命中条件时在同一事务内查明真实状态，给出精准错误码
            cur.execute(
                """
                SELECT thread_id, user_id, workspace_id, is_deleted
                FROM chat_threads
                WHERE thread_id = %s
                LIMIT 1
                """,
                (thread_id,),
            )
            conflict_row = cur.fetchone()
            return None, (dict(conflict_row) if conflict_row is not None else None)

    claimed, conflict_row = await db.run_in_transaction(_atomic_claim_tx)
    if claimed is not None:
        return serialize_thread_meta(claimed)

    if conflict_row is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "THREAD_CLAIM_CONFLICT", "message": "会话并发创建冲突，请重试。"},
        )

    owner_uid = conflict_row.get("user_id")
    if owner_uid is None or int(owner_uid) != int(user_id):
        raise HTTPException(
            status_code=403,
            detail={"code": "THREAD_FORBIDDEN", "message": "无权向他人或无归属会话发送消息。"},
        )
    if bool(conflict_row.get("is_deleted")):
        raise HTTPException(
            status_code=404,
            detail={"code": "THREAD_DELETED", "message": f"会话 [{thread_id}] 已删除，请新建会话。"},
        )
    if int(conflict_row["workspace_id"]) != int(target_ws_id):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "WORKSPACE_MISMATCH",
                "message": "请求的工作区与该会话所属工作区不一致，禁止跨工作区续聊。",
            },
        )
    raise HTTPException(
        status_code=409,
        detail={"code": "THREAD_CLAIM_CONFLICT", "message": "会话状态已变更，请刷新后重试。"},
    )


async def touch_thread_preview(thread_id: str, user_id: int, preview_text: str | None = None) -> None:
    """流式回复完成后刷新会话 updated_at（仅在归属本人且未软删时生效，防并发删除回写）。"""
    if preview_text and preview_text.strip():
        preview = _build_message_preview(preview_text)

        def _upd_tx(conn: Connection[Any]) -> None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE chat_threads
                    SET last_message_preview = %s, updated_at = NOW()
                    WHERE thread_id = %s AND user_id = %s AND is_deleted = FALSE
                    """,
                    (preview, thread_id, user_id),
                )

        await db.run_in_transaction(_upd_tx)
    else:
        def _touch_tx(conn: Connection[Any]) -> None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE chat_threads
                    SET updated_at = NOW()
                    WHERE thread_id = %s AND user_id = %s AND is_deleted = FALSE
                    """,
                    (thread_id, user_id),
                )

        await db.run_in_transaction(_touch_tx)


def _resolve_kb_path_or_http(filename: str, *, must_exist: bool = False) -> Path:
    try:
        return resolve_safe_kb_path(settings.kb_docs_dir, filename, must_exist=must_exist)
    except KbFileSecurityError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


def _extract_markdown_title(file_path: Path) -> str:
    try:
        with file_path.open("r", encoding="utf-8") as fh:
            for _ in range(30):
                line = fh.readline()
                if not line:
                    break
                match = _H1_TITLE_RE.match(line.strip())
                if match:
                    return match.group(1).strip()
    except OSError:
        pass
    return file_path.stem


# ============================================================
# 1. 认证端点（/api/auth/*）
# ============================================================


@router.post("/api/auth/login")
async def auth_login(req: LoginRequest, response: Response) -> dict[str, Any]:
    username = req.username.strip()
    row = await db.fetch_one(
        """
        SELECT id, username, display_name, password_hash, role, is_active,
               allowed_tenants, created_at, token_version, data_scope
        FROM users
        WHERE username = %s
        LIMIT 1
        """,
        (username,),
    )
    if row is None or not verify_password(req.password, str(row.get("password_hash") or "")):
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_CREDENTIALS", "message": "用户名或密码错误。"},
        )
    if not bool(row.get("is_active")):
        raise HTTPException(
            status_code=403,
            detail={"code": "ACCOUNT_DISABLED", "message": "该账号已被管理员停用，请联系系统管理员。"},
        )

    user = row_to_authenticated_user(row)
    token = create_access_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        token_version=user.token_version,
    )
    response.set_cookie(
        key=ACCESS_TOKEN_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_production_mode(),
        samesite="lax",
        path="/",
        max_age=max(1, int(settings.jwt_expire_hours)) * 3600,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": user.to_dict(),
    }


@router.post("/api/auth/register")
async def auth_register(req: RegisterRequest, response: Response) -> dict[str, Any]:
    """自助注册：强制普通客服 (operator) 角色，校验强密码后落库并自动登录。"""
    username = req.username.strip()
    display_name = req.display_name.strip()
    if not display_name:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_DISPLAY_NAME", "message": "显示名不能为空。"},
        )
    pw_hash = hash_password(req.password)

    def _register_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (username, display_name, password_hash, role, is_active, allowed_tenants)
                VALUES (%s, %s, %s, 'operator', TRUE, '[]'::jsonb)
                RETURNING id, username, display_name, role, is_active, allowed_tenants, created_at, token_version, data_scope
                """,
                (username, display_name, pw_hash),
            )
            row = cur.fetchone()
            assert row is not None
            return dict(row)

    try:
        created = await db.run_in_transaction(_register_tx)
    except UniqueViolation as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "USERNAME_EXISTS", "message": f"用户名 [{username}] 已被注册，请更换账号。"},
        ) from exc

    user = row_to_authenticated_user(created)
    token = create_access_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        token_version=user.token_version,
    )
    response.set_cookie(
        key=ACCESS_TOKEN_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_production_mode(),
        samesite="lax",
        path="/",
        max_age=max(1, int(settings.jwt_expire_hours)) * 3600,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": user.to_dict(),
    }


@router.post("/api/auth/logout")
async def auth_logout(request: Request, response: Response) -> dict[str, Any]:
    """登出：若携带有效登录态则立即递增 token_version 使旧 JWT 全部作废，并清除 Cookie。"""
    current = await try_resolve_user_without_raising(request)
    if current is not None:
        def _bump_tv_tx(conn: Connection[Any]) -> None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET token_version = token_version + 1, updated_at = NOW()
                    WHERE id = %s
                    """,
                    (current.id,),
                )

        await db.run_in_transaction(_bump_tv_tx)

    response.delete_cookie(
        key=ACCESS_TOKEN_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=is_production_mode(),
        samesite="lax",
    )
    return {"ok": True}


@router.get("/api/auth/me")
async def auth_me(
    user: AuthenticatedUser = Depends(require_current_user),
) -> dict[str, Any]:
    workspaces = await list_all_workspaces()
    return {
        "user": user.to_dict(),
        "workspaces": workspaces,
    }


# ============================================================
# 2. 工作区与用户会话管理（/api/workspaces & /api/threads/{id}）
# ============================================================


_MAX_GROUPS_PER_USER_WORKSPACE = 10


def _normalize_group_name(raw_name: str | None) -> str:
    if raw_name is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_GROUP_NAME", "message": "分组名称不能为空。"},
        )
    cleaned = raw_name.strip()
    if not cleaned or len(cleaned) > 20:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_GROUP_NAME", "message": "分组名称长度需为 1~20 个字符。"},
        )
    return cleaned


@router.get("/api/workspaces")
async def get_workspaces(
    _user: AuthenticatedUser = Depends(require_current_user),
) -> dict[str, Any]:
    workspaces = await list_all_workspaces()
    return {"workspaces": workspaces}


@router.get("/api/groups")
async def list_chat_groups(
    workspace_id: int | None = None,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    target_ws_id = await resolve_workspace_id(workspace_id)
    rows = await db.fetch_all(
        """
        SELECT id, workspace_id, name, sort_order, created_at, updated_at
        FROM chat_groups
        WHERE user_id = %s AND workspace_id = %s
        ORDER BY sort_order ASC, id ASC
        """,
        (user.id, target_ws_id),
    )
    return {"groups": [serialize_chat_group(r) for r in rows]}


@router.post("/api/groups")
async def create_chat_group(
    req: ChatGroupCreateRequest,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    cleaned_name = _normalize_group_name(req.name)
    target_ws_id = await resolve_workspace_id(req.workspace_id)

    def _create_group_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            # 锁住当前用户行，串行化该用户的建组计数校验，防并发超限
            cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user.id,))
            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM chat_groups
                WHERE user_id = %s AND workspace_id = %s
                """,
                (user.id, target_ws_id),
            )
            count_row = cur.fetchone()
            existing_count = int(count_row["cnt"]) if count_row is not None else 0
            if existing_count >= _MAX_GROUPS_PER_USER_WORKSPACE:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "GROUP_LIMIT_EXCEEDED",
                        "message": f"每个工作区最多创建 {_MAX_GROUPS_PER_USER_WORKSPACE} 个会话分组。",
                    },
                )
            try:
                cur.execute(
                    """
                    INSERT INTO chat_groups (user_id, workspace_id, name)
                    VALUES (%s, %s, %s)
                    RETURNING id, workspace_id, name, sort_order, created_at, updated_at
                    """,
                    (user.id, target_ws_id, cleaned_name),
                )
            except UniqueViolation as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "GROUP_NAME_EXISTS", "message": f"分组名称「{cleaned_name}」已存在。"},
                ) from exc
            created = cur.fetchone()
            assert created is not None
            return dict(created)

    row = await db.run_in_transaction(_create_group_tx)
    return serialize_chat_group(row)


@router.patch("/api/groups/{group_id}")
async def update_chat_group(
    group_id: int,
    req: ChatGroupUpdateRequest,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    fields_set = req.model_fields_set
    set_clauses: list[str] = []
    params: list[Any] = []
    cleaned_name: str | None = None

    if "name" in fields_set:
        cleaned_name = _normalize_group_name(req.name)
        set_clauses.append("name = %s")
        params.append(cleaned_name)

    if "sort_order" in fields_set:
        if req.sort_order is None or isinstance(req.sort_order, bool):
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_SORT_ORDER", "message": "sort_order 必须为整数。"},
            )
        set_clauses.append("sort_order = %s")
        params.append(int(req.sort_order))

    set_clauses.append("updated_at = NOW()")

    def _update_group_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, user_id FROM chat_groups WHERE id = %s FOR UPDATE",
                (group_id,),
            )
            existing = cur.fetchone()
            if existing is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "GROUP_NOT_FOUND", "message": f"分组 [{group_id}] 不存在。"},
                )
            if int(existing["user_id"]) != user.id:
                raise HTTPException(
                    status_code=403,
                    detail={"code": "GROUP_FORBIDDEN", "message": "无权修改他人会话分组。"},
                )
            try:
                cur.execute(
                    f"""
                    UPDATE chat_groups
                    SET {', '.join(set_clauses)}
                    WHERE id = %s AND user_id = %s
                    RETURNING id, workspace_id, name, sort_order, created_at, updated_at
                    """,
                    [*params, group_id, user.id],
                )
            except UniqueViolation as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "GROUP_NAME_EXISTS", "message": f"分组名称「{cleaned_name}」已存在。"},
                ) from exc
            updated = cur.fetchone()
            assert updated is not None
            return dict(updated)

    row = await db.run_in_transaction(_update_group_tx)
    return serialize_chat_group(row)


@router.delete("/api/groups/{group_id}")
async def delete_chat_group(
    group_id: int,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    def _delete_group_tx(conn: Connection[Any]) -> None:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, user_id FROM chat_groups WHERE id = %s FOR UPDATE",
                (group_id,),
            )
            existing = cur.fetchone()
            if existing is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "GROUP_NOT_FOUND", "message": f"分组 [{group_id}] 不存在。"},
                )
            if int(existing["user_id"]) != user.id:
                raise HTTPException(
                    status_code=403,
                    detail={"code": "GROUP_FORBIDDEN", "message": "无权删除他人会话分组。"},
                )
            # 先解绑关联会话的 group_id，绝不删除会话本身
            cur.execute(
                "UPDATE chat_threads SET group_id = NULL WHERE group_id = %s AND user_id = %s",
                (group_id, user.id),
            )
            cur.execute(
                "DELETE FROM chat_groups WHERE id = %s AND user_id = %s",
                (group_id, user.id),
            )

    await db.run_in_transaction(_delete_group_tx)
    return {"deleted": True, "id": group_id}


@router.patch("/api/threads/{thread_id}")
async def update_thread_meta(
    thread_id: str,
    req: ThreadUpdateRequest,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    """仅更新请求显式传入的字段，单事务 WHERE 限定 user_id 且未软删，彻底消除并发覆盖与 500。"""
    fields_set = req.model_fields_set
    set_clauses: list[str] = []
    params: list[Any] = []
    target_group_id: int | None = None
    has_group_id_update = "group_id" in fields_set

    if "title" in fields_set and req.title is not None:
        cleaned_title = req.title.strip()[:120]
        if not cleaned_title:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_TITLE", "message": "会话标题不能为空。"},
            )
        set_clauses.append("title = %s")
        params.append(cleaned_title)

    if "is_pinned" in fields_set and req.is_pinned is not None:
        set_clauses.append("is_pinned = %s")
        params.append(bool(req.is_pinned))

    if "is_archived" in fields_set and req.is_archived is not None:
        set_clauses.append("is_archived = %s")
        params.append(bool(req.is_archived))

    if has_group_id_update:
        if req.group_id is None:
            set_clauses.append("group_id = NULL")
        else:
            if isinstance(req.group_id, bool) or req.group_id <= 0:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "INVALID_GROUP_ID", "message": "分组 ID 必须为正整数。"},
                )
            target_group_id = int(req.group_id)
            set_clauses.append("group_id = %s")
            params.append(target_group_id)

    set_clauses.append("updated_at = NOW()")

    def _update_tx(conn: Connection[Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with conn.cursor() as cur:
            if target_group_id is not None:
                cur.execute(
                    "SELECT thread_id, user_id, workspace_id, is_deleted FROM chat_threads WHERE thread_id = %s FOR UPDATE",
                    (thread_id,),
                )
                thread_row = cur.fetchone()
                if thread_row is None:
                    return None, None
                owner_uid = thread_row.get("user_id")
                if owner_uid is None or int(owner_uid) != user.id:
                    return None, dict(thread_row)
                if bool(thread_row.get("is_deleted")):
                    return None, dict(thread_row)

                cur.execute(
                    "SELECT id, user_id, workspace_id FROM chat_groups WHERE id = %s LIMIT 1",
                    (target_group_id,),
                )
                group_row = cur.fetchone()
                if group_row is None:
                    raise HTTPException(
                        status_code=404,
                        detail={"code": "GROUP_NOT_FOUND", "message": f"分组 [{target_group_id}] 不存在。"},
                    )
                if (
                    int(group_row["user_id"]) != user.id
                    or int(group_row["workspace_id"]) != int(thread_row["workspace_id"])
                ):
                    raise HTTPException(
                        status_code=403,
                        detail={"code": "GROUP_FORBIDDEN", "message": "无权将他人或跨工作区分组绑定到该会话。"},
                    )

            cur.execute(
                f"""
                UPDATE chat_threads
                SET {', '.join(set_clauses)}
                WHERE thread_id = %s AND user_id = %s AND is_deleted = FALSE
                RETURNING thread_id, user_id, owner_operator_id, workspace_id, group_id, title,
                          is_pinned, is_archived, is_deleted, last_message_preview,
                          created_at, updated_at
                """,
                [*params, thread_id, user.id],
            )
            updated_row = cur.fetchone()
            if updated_row is not None:
                return dict(updated_row), None

            cur.execute(
                "SELECT thread_id, user_id, is_deleted FROM chat_threads WHERE thread_id = %s LIMIT 1",
                (thread_id,),
            )
            current_row = cur.fetchone()
            return None, (dict(current_row) if current_row is not None else None)

    updated, current_row = await db.run_in_transaction(_update_tx)
    if updated is not None:
        return serialize_thread_meta(updated)

    if current_row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "THREAD_NOT_FOUND", "message": f"会话 [{thread_id}] 不存在。"},
        )
    owner_uid = current_row.get("user_id")
    if owner_uid is None or int(owner_uid) != user.id:
        raise HTTPException(
            status_code=403,
            detail={"code": "THREAD_FORBIDDEN", "message": "无权修改他人或无归属会话。"},
        )
    raise HTTPException(
        status_code=404,
        detail={"code": "THREAD_DELETED", "message": f"会话 [{thread_id}] 已删除。"},
    )


class ThreadBatchDeleteIn(BaseModel):
    thread_ids: list[str] = Field(..., min_length=1, max_length=100)

    @field_validator("thread_ids")
    @classmethod
    def validate_thread_ids(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for raw in values:
            tid = raw.strip()
            if not tid or len(tid) > 128:
                raise ValueError("thread_id 不能为空且长度不能超过 128 个字符。")
            if tid not in seen:
                seen.add(tid)
                deduped.append(tid)
        if not deduped:
            raise ValueError("thread_ids 不能为空。")
        return deduped


@router.post("/api/threads/batch-delete")
async def batch_delete_threads(
    payload: ThreadBatchDeleteIn,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    def _batch_delete_tx(conn: Connection[Any]) -> list[str]:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE chat_threads
                SET is_deleted = TRUE, updated_at = NOW()
                WHERE thread_id = ANY(%s) AND user_id = %s AND is_deleted = FALSE
                RETURNING thread_id
                """,
                (payload.thread_ids, user.id),
            )
            rows = cur.fetchall()
            return [str(r["thread_id"]) for r in rows]

    deleted_ids = await db.run_in_transaction(_batch_delete_tx)
    return {
        "ok": True,
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
    }


@router.delete("/api/threads/{thread_id}")
async def delete_thread_meta(
    thread_id: str,
    user: AuthenticatedUser = Depends(require_chat_user),
) -> dict[str, Any]:
    def _delete_tx(conn: Connection[Any]) -> tuple[bool, dict[str, Any] | None]:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE chat_threads
                SET is_deleted = TRUE, updated_at = NOW()
                WHERE thread_id = %s AND user_id = %s AND is_deleted = FALSE
                RETURNING thread_id
                """,
                (thread_id, user.id),
            )
            if cur.fetchone() is not None:
                return True, None
            cur.execute(
                "SELECT thread_id, user_id, is_deleted FROM chat_threads WHERE thread_id = %s LIMIT 1",
                (thread_id,),
            )
            row = cur.fetchone()
            return False, (dict(row) if row is not None else None)

    deleted, current_row = await db.run_in_transaction(_delete_tx)
    if deleted:
        return {"ok": True, "thread_id": thread_id}

    if current_row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "THREAD_NOT_FOUND", "message": f"会话 [{thread_id}] 不存在。"},
        )
    owner_uid = current_row.get("user_id")
    if owner_uid is None or int(owner_uid) != user.id:
        raise HTTPException(
            status_code=403,
            detail={"code": "THREAD_FORBIDDEN", "message": "无权删除他人或无归属会话。"},
        )
    raise HTTPException(
        status_code=404,
        detail={"code": "THREAD_DELETED", "message": f"会话 [{thread_id}] 已删除。"},
    )


# ============================================================
# 3. 独立管理后台（/api/admin/**，强校验 role === 'admin'）
# ============================================================


@router.get("/api/admin/users")
async def admin_list_users(
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    rows = await db.fetch_all(
        """
        SELECT id, username, display_name, role, is_active, allowed_tenants, created_at, token_version, data_scope
        FROM users
        ORDER BY id ASC
        """
    )
    return {"users": [row_to_authenticated_user(r).to_dict() for r in rows]}


@router.post("/api/admin/users")
async def admin_create_user(
    req: AdminCreateUserRequest,
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    username = req.username.strip()
    display_name = req.display_name.strip()
    tenants = normalize_tenants(req.allowed_tenants)
    data_scope = normalize_data_scope(req.data_scope.model_dump() if req.data_scope else None)
    pw_hash = hash_password(req.password)

    def _create_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (username, display_name, password_hash, role, is_active, allowed_tenants, data_scope)
                VALUES (%s, %s, %s, %s, TRUE, %s::jsonb, %s::jsonb)
                RETURNING id, username, display_name, role, is_active, allowed_tenants, created_at, token_version, data_scope
                """,
                (
                    username, display_name, pw_hash, req.role,
                    json.dumps(tenants, ensure_ascii=False), json.dumps(data_scope, ensure_ascii=False),
                ),
            )
            row = cur.fetchone()
            assert row is not None
            return dict(row)

    try:
        created = await db.run_in_transaction(_create_tx)
    except UniqueViolation as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "USERNAME_EXISTS", "message": f"用户名 [{username}] 已存在。"},
        ) from exc
    return row_to_authenticated_user(created).to_dict()


@router.patch("/api/admin/users/{user_id}")
async def admin_update_user(
    user_id: int,
    req: AdminUpdateUserRequest,
    admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    """在单事务 FOR UPDATE 锁内串行校验管理员不变量，仅更新显式字段，并在改密/停用/变角色时撤销旧 JWT。"""
    fields_set = req.model_fields_set
    new_pw_hash = hash_password(req.password) if ("password" in fields_set and req.password is not None) else None

    def _update_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            # 按 id ASC 锁定操作人、目标用户及全部活跃管理员，杜绝双管理员并发互降死锁与竞态
            cur.execute(
                """
                SELECT id, username, display_name, role, is_active, allowed_tenants, created_at, token_version
                FROM users
                WHERE id = %s OR id = %s OR (role = 'admin' AND is_active = TRUE)
                ORDER BY id ASC
                FOR UPDATE
                """,
                (user_id, admin.id),
            )
            locked_rows = {int(r["id"]): dict(r) for r in cur.fetchall()}

            actor = locked_rows.get(admin.id)
            if actor is None or not bool(actor["is_active"]) or str(actor["role"]) != "admin":
                raise HTTPException(
                    status_code=403,
                    detail={"code": "ADMIN_REQUIRED", "message": "当前管理员权限状态已失效。"},
                )

            target = locked_rows.get(user_id)
            if target is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "USER_NOT_FOUND", "message": f"账号 [{user_id}] 不存在。"},
                )

            new_role = req.role if ("role" in fields_set and req.role is not None) else str(target["role"])
            new_active = (
                bool(req.is_active)
                if ("is_active" in fields_set and req.is_active is not None)
                else bool(target["is_active"])
            )

            # 1. 禁止停用或降级当前操作者自己
            if user_id == admin.id and (not new_active or new_role != "admin"):
                raise HTTPException(
                    status_code=400,
                    detail={"code": "SELF_ADMIN_PROTECTED", "message": "禁止停用或降级当前登录的管理员自身账号。"},
                )

            # 2. 锁内精确统计除目标外的其他活跃管理员数量，防并发把最后一名超管移除
            was_active_admin = str(target["role"]) == "admin" and bool(target["is_active"])
            will_be_active_admin = new_role == "admin" and new_active
            if was_active_admin and not will_be_active_admin:
                other_active_admins = [
                    uid
                    for uid, r in locked_rows.items()
                    if uid != user_id and str(r["role"]) == "admin" and bool(r["is_active"])
                ]
                if not other_active_admins:
                    raise HTTPException(
                        status_code=400,
                        detail={"code": "LAST_ADMIN_PROTECTED", "message": "禁止停用或降级最后一个活跃的系统管理员。"},
                    )

            set_clauses: list[str] = []
            params: list[Any] = []
            revoke_tokens = False

            if "display_name" in fields_set and req.display_name is not None:
                set_clauses.append("display_name = %s")
                params.append(req.display_name.strip())
            if "role" in fields_set and req.role is not None:
                set_clauses.append("role = %s")
                params.append(new_role)
                if new_role != str(target["role"]):
                    revoke_tokens = True
            if "is_active" in fields_set and req.is_active is not None:
                set_clauses.append("is_active = %s")
                params.append(new_active)
                if not new_active:
                    revoke_tokens = True
            if "allowed_tenants" in fields_set and req.allowed_tenants is not None:
                set_clauses.append("allowed_tenants = %s::jsonb")
                params.append(json.dumps(normalize_tenants(req.allowed_tenants), ensure_ascii=False))
            if req.data_scope is not None:
                set_clauses.append("data_scope = %s::jsonb")
                params.append(json.dumps(normalize_data_scope(req.data_scope.model_dump()), ensure_ascii=False))
            if new_pw_hash is not None:
                set_clauses.append("password_hash = %s")
                params.append(new_pw_hash)
                revoke_tokens = True

            if revoke_tokens:
                set_clauses.append("token_version = token_version + 1")

            set_clauses.append("updated_at = NOW()")
            cur.execute(
                f"""
                UPDATE users
                SET {', '.join(set_clauses)}
                WHERE id = %s
                RETURNING id, username, display_name, role, is_active, allowed_tenants, created_at, token_version, data_scope
                """,
                [*params, user_id],
            )
            row = cur.fetchone()
            assert row is not None
            return dict(row)

    updated = await db.run_in_transaction(_update_tx)
    return row_to_authenticated_user(updated).to_dict()


@router.get("/api/admin/workspaces")
async def admin_list_workspaces(
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    return {"workspaces": await list_all_workspaces()}


@router.post("/api/admin/workspaces")
async def admin_create_workspace(
    req: AdminCreateWorkspaceRequest,
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    slug = req.slug.strip().lower()
    name = req.name.strip()
    desc = req.description.strip()

    def _create_ws_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            # 串行锁定工作区，配合 uq_workspaces_single_default 唯一索引防并发双默认
            cur.execute("SELECT id, is_default FROM workspaces ORDER BY id ASC FOR UPDATE")
            if req.is_default:
                cur.execute("UPDATE workspaces SET is_default = FALSE, updated_at = NOW() WHERE is_default = TRUE")
            cur.execute(
                """
                INSERT INTO workspaces (slug, name, description, is_default)
                VALUES (%s, %s, %s, %s)
                RETURNING id, slug, name, description, is_default, created_at
                """,
                (slug, name, desc, bool(req.is_default)),
            )
            row = cur.fetchone()
            assert row is not None
            return dict(row)

    try:
        created = await db.run_in_transaction(_create_ws_tx)
    except UniqueViolation as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "WORKSPACE_SLUG_EXISTS", "message": f"工作区标识 [{slug}] 已存在。"},
        ) from exc
    return serialize_workspace(created)


@router.patch("/api/admin/workspaces/{workspace_id}")
async def admin_update_workspace(
    workspace_id: int,
    req: AdminUpdateWorkspaceRequest,
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    fields_set = req.model_fields_set

    def _update_ws_tx(conn: Connection[Any]) -> dict[str, Any]:
        with conn.cursor() as cur:
            cur.execute("SELECT id, slug, name, description, is_default, created_at FROM workspaces ORDER BY id ASC FOR UPDATE")
            rows = {int(r["id"]): dict(r) for r in cur.fetchall()}
            existing = rows.get(workspace_id)
            if existing is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "WORKSPACE_NOT_FOUND", "message": f"工作区 [{workspace_id}] 不存在。"},
                )

            new_default = (
                bool(req.is_default)
                if ("is_default" in fields_set and req.is_default is not None)
                else bool(existing["is_default"])
            )
            if bool(existing["is_default"]) and not new_default:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "DEFAULT_WORKSPACE_REQUIRED",
                        "message": "系统必须保留一个默认工作区；请将其他工作区设为默认以完成切换。",
                    },
                )

            if new_default and not bool(existing["is_default"]):
                cur.execute(
                    "UPDATE workspaces SET is_default = FALSE, updated_at = NOW() WHERE is_default = TRUE AND id <> %s",
                    (workspace_id,),
                )

            set_clauses: list[str] = []
            params: list[Any] = []
            if "name" in fields_set and req.name is not None:
                set_clauses.append("name = %s")
                params.append(req.name.strip())
            if "description" in fields_set and req.description is not None:
                set_clauses.append("description = %s")
                params.append(req.description.strip())
            if "is_default" in fields_set and req.is_default is not None:
                set_clauses.append("is_default = %s")
                params.append(new_default)
            set_clauses.append("updated_at = NOW()")

            cur.execute(
                f"""
                UPDATE workspaces
                SET {', '.join(set_clauses)}
                WHERE id = %s
                RETURNING id, slug, name, description, is_default, created_at
                """,
                [*params, workspace_id],
            )
            row = cur.fetchone()
            assert row is not None
            return dict(row)

    updated = await db.run_in_transaction(_update_ws_tx)
    return serialize_workspace(updated)


@router.delete("/api/admin/workspaces/{workspace_id}")
async def admin_delete_workspace(
    workspace_id: int,
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    def _delete_ws_tx(conn: Connection[Any]) -> None:
        with conn.cursor() as cur:
            cur.execute("SELECT id, is_default FROM workspaces ORDER BY id ASC FOR UPDATE")
            rows = {int(r["id"]): dict(r) for r in cur.fetchall()}
            existing = rows.get(workspace_id)
            if existing is None:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "WORKSPACE_NOT_FOUND", "message": f"工作区 [{workspace_id}] 不存在。"},
                )
            if bool(existing["is_default"]):
                raise HTTPException(
                    status_code=400,
                    detail={"code": "DEFAULT_WORKSPACE_PROTECTED", "message": "禁止删除默认工作区。"},
                )
            fallback_id = next(
                (uid for uid, r in rows.items() if uid != workspace_id and bool(r["is_default"])),
                None,
            )
            if fallback_id is not None:
                cur.execute(
                    "UPDATE chat_threads SET workspace_id = %s WHERE workspace_id = %s",
                    (fallback_id, workspace_id),
                )
            cur.execute("DELETE FROM workspaces WHERE id = %s", (workspace_id,))

    await db.run_in_transaction(_delete_ws_tx)
    return {"ok": True}


@router.get("/api/admin/settings")
async def admin_get_settings(
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    return build_public_settings_view()


@router.patch("/api/admin/settings")
async def admin_update_settings(
    req: AdminUpdateSettingsRequest,
    admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    old_llm_timeout = settings.llm_timeout_seconds
    updates = req.model_dump(exclude_none=True)
    if "llm_model" in updates and not str(updates["llm_model"]).strip():
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_LLM_MODEL", "message": "模型名称不能为空白。"},
        )
    result = await persist_runtime_settings(updates, updated_by=admin.id)
    if "llm_timeout_seconds" in updates and settings.llm_timeout_seconds != old_llm_timeout:
        await close_llm_http_client()
    return result


@router.get("/api/admin/kb/docs")
async def admin_list_kb_docs(
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    safe_files = list_safe_kb_markdown_files(settings.kb_docs_dir)
    if not safe_files:
        return {"docs": []}

    chunk_rows = await db.fetch_all(
        """
        SELECT d.doc_key, COUNT(c.id) AS chunk_count
        FROM kb_documents d
        LEFT JOIN kb_chunks c ON c.document_id = d.id
        GROUP BY d.doc_key
        """
    )
    chunk_counts = {str(r["doc_key"]): int(r["chunk_count"] or 0) for r in chunk_rows}

    docs: list[dict[str, Any]] = []
    for path in safe_files:
        stat = path.stat()
        docs.append(
            {
                "filename": path.name,
                "title": _extract_markdown_title(path),
                "size_bytes": int(stat.st_size),
                "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                "chunk_count": chunk_counts.get(path.stem, 0),
            }
        )
    return {"docs": docs}


@router.get("/api/admin/kb/docs/{filename}")
async def admin_get_kb_doc(
    filename: str,
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    target = _resolve_kb_path_or_http(filename, must_exist=True)
    content = target.read_text(encoding="utf-8")
    return {"filename": target.name, "content": content}


@router.put("/api/admin/kb/docs/{filename}")
async def admin_put_kb_doc(
    filename: str,
    req: AdminUpdateKbDocRequest,
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    raw_bytes = req.content.encode("utf-8")
    if len(raw_bytes) > MAX_KB_DOC_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "KB_FILE_TOO_LARGE",
                "message": f"知识库文档正文超过上限（最大 {MAX_KB_DOC_BYTES // (1024 * 1024)}MB）。",
            },
        )
    target = _resolve_kb_path_or_http(filename, must_exist=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw_bytes)
    return {
        "ok": True,
        "filename": target.name,
        "size_bytes": len(raw_bytes),
    }


@router.post("/api/admin/kb/reindex")
async def admin_reindex_kb(
    _admin: AuthenticatedUser = Depends(require_admin_user),
) -> dict[str, Any]:
    summary = await ingest_directory(docs_dir=settings.kb_docs_dir)
    retriever.invalidate_cache()
    await retriever._ensure_bm25_index()
    return {
        "ok": True,
        "doc_count": summary.docs_processed,
        "chunk_count": summary.chunks_written,
    }
