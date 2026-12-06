"""案例库、案例反馈与管理统计接口。"""

from __future__ import annotations

import asyncio
import logging
from math import isfinite
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StringConstraints

from wms_agent.api.auth import AuthenticatedUser, require_admin_user, require_current_user
from wms_agent.api.routes_v2 import ensure_thread_access, resolve_workspace_id
from wms_agent.api.schemas import CaseCreateRequest, CaseFeedbackRequest, CaseUpdateRequest
from wms_agent.config import settings
from wms_agent.db import db, to_pgvector_literal
from wms_agent.rag.case_retriever import normalize_query_pattern
from wms_agent.rag.clients import embedding_client

router = APIRouter(tags=["cases"])
logger = logging.getLogger(__name__)
User = Annotated[AuthenticatedUser, Depends(require_current_user)]
Admin = Annotated[AuthenticatedUser, Depends(require_admin_user)]
WorkspaceFilter = Annotated[int | None, Query(ge=1)]
CaseStatus = Literal["draft", "pending_review", "published", "rejected", "archived"]
CASE_COLUMNS = """
    id, workspace_id, source_thread_id, title, category, pattern_key, symptom,
    resolution, tags, status, hit_count, confirmed_hit_count, created_by,
    reviewed_by, created_at, updated_at
"""


class DraftRequest(BaseModel):
    user_query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    assistant_answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    title: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, min_length=1, max_length=64)


class NoteRequest(BaseModel):
    note_type: Literal["operator_tip", "dev_fix", "root_cause"]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _case_or_404(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        raise HTTPException(404, "案例不存在或不可见")
    return row


async def _case_embedding(req: CaseCreateRequest) -> str | None:
    try:
        async with asyncio.timeout(2):
            vector = await embedding_client.embed_query(
                f"{req.title}\n{req.symptom}\n{req.resolution}"
            )
        if len(vector) == 1024 and all(isfinite(value) for value in vector):
            return to_pgvector_literal(vector)
    except Exception as exc:
        logger.warning("案例向量生成失败，按空向量保存 (%s)", type(exc).__name__)
    return None


@router.get("/api/cases")
async def list_cases(
    user: User,
    workspace_id: WorkspaceFilter = None,
    status: CaseStatus | None = None,
    category: str | None = None,
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    filters = []
    if user.role != "admin":
        filters.append("status = 'published'")
    params: list[Any] = []
    for column, value in (("workspace_id", workspace_id), ("status", status), ("category", category)):
        if value is not None:
            filters.append(f"{column} = %s")
            params.append(value)
    if q and q.strip():
        filters.append("concat_ws(' ', title, symptom, resolution, pattern_key, tags::text) ILIKE %s")
        params.append(f"%{q.strip()}%")
    where = " AND ".join(filters) or "TRUE"
    total = await db.fetch_one(f"SELECT COUNT(*) AS total FROM resolved_cases WHERE {where}", params)
    rows = await db.fetch_all(
        f"""
        SELECT {CASE_COLUMNS},
               (SELECT COUNT(*) FROM case_notes n WHERE n.case_id = c.id) AS notes_count
        FROM resolved_cases c WHERE {where}
        ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s
        """,
        [*params, limit, offset],
    )
    return {"cases": rows, "total": total["total"] if total else 0}


@router.get("/api/cases/{case_id}")
async def get_case(case_id: int, user: User) -> dict[str, Any]:
    case = _case_or_404(await db.fetch_one(
        f"SELECT {CASE_COLUMNS} FROM resolved_cases WHERE id = %s AND (%s OR status = 'published')",
        (case_id, user.role == "admin"),
    ))
    case["notes"] = await db.fetch_all(
        "SELECT * FROM case_notes WHERE case_id = %s ORDER BY created_at, id", (case_id,)
    )
    return case


@router.post("/api/cases/draft-from-chat")
async def draft_from_chat(req: DraftRequest, user: User) -> dict[str, Any]:
    _, pattern_key, inferred_category = normalize_query_pattern(req.user_query)
    category = req.category or inferred_category
    return {
        "title": req.title or " ".join(req.user_query.split())[:200],
        "category": category,
        "pattern_key": pattern_key,
        "symptom": req.user_query,
        "resolution": req.assistant_answer,
        "tags": [category] if category != "general" else [],
    }


@router.post("/api/cases", status_code=201)
async def create_case(req: CaseCreateRequest, user: User) -> dict[str, Any]:
    workspace_id = await resolve_workspace_id(req.workspace_id)
    if req.source_thread_id:
        thread = await ensure_thread_access(
            req.source_thread_id, current_user_id=user.id, require_exists=True
        )
        if thread and thread["workspace_id"] != workspace_id:
            raise HTTPException(400, "来源会话与案例工作区不一致")
    # admin 始终直接发布；其余账号按 case_publish_mode：direct→published，review→pending_review
    if user.role == "admin" or settings.case_publish_mode != "review":
        status: CaseStatus = "published"
    else:
        status = "pending_review"
    pattern_key = req.pattern_key
    if not pattern_key:
        _, pattern_key, _ = normalize_query_pattern(req.symptom)
    embedding = await _case_embedding(req)
    row = await db.fetch_one(
        f"""
        INSERT INTO resolved_cases (
            workspace_id, source_thread_id, title, category, pattern_key, symptom,
            resolution, tags, status, embedding, created_by
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s)
        RETURNING {CASE_COLUMNS}
        """,
        (workspace_id, req.source_thread_id, req.title, req.category, pattern_key,
         req.symptom, req.resolution, Jsonb(req.tags), status, embedding, user.id),
    )
    assert row is not None
    return row


@router.patch("/api/cases/{case_id}")
async def update_case(case_id: int, req: CaseUpdateRequest, user: User) -> dict[str, Any]:
    if user.role not in {"developer", "admin"}:
        raise HTTPException(403, "仅开发人员和管理员可编辑案例")
    changes = {
        name: value
        for name, value in req.model_dump(exclude_unset=True).items()
        if value is not None or name == "pattern_key"
    }
    if "status" in changes:
        if user.role != "admin":
            raise HTTPException(403, "仅管理员可变更案例状态")
        if req.status not in {"draft", "pending_review", "published", "rejected", "archived"}:
            raise HTTPException(422, "无效的案例状态")
        changes["reviewed_by"] = user.id
    if "tags" in changes:
        changes["tags"] = Jsonb(changes["tags"])
    if changes.keys() & {"title", "symptom", "resolution"}:
        changes["embedding"] = None
    if not changes:
        return await get_case(case_id, user)
    assignments = ", ".join(f"{field} = %s" for field in changes)
    return _case_or_404(await db.fetch_one(
        f"""
        UPDATE resolved_cases SET {assignments}, updated_at = NOW()
        WHERE id = %s AND (%s OR status = 'published') RETURNING {CASE_COLUMNS}
        """,
        [*changes.values(), case_id, user.role == "admin"],
    ))


@router.delete("/api/cases/{case_id}", status_code=204)
async def delete_case(case_id: int, user: Admin) -> Response:
    _case_or_404(await db.fetch_one("DELETE FROM resolved_cases WHERE id = %s RETURNING id", (case_id,)))
    return Response(status_code=204)


@router.post("/api/cases/{case_id}/notes", status_code=201)
async def create_note(case_id: int, req: NoteRequest, user: User) -> dict[str, Any]:
    if user.role not in {"developer", "admin"} and req.note_type != "operator_tip":
        raise HTTPException(403, "当前角色只能添加操作提示")
    return _case_or_404(await db.fetch_one(
        """
        INSERT INTO case_notes (case_id, author_id, author_name, author_role, note_type, content)
        SELECT id, %s, %s, %s, %s, %s FROM resolved_cases
        WHERE id = %s AND (%s OR status = 'published')
        RETURNING *
        """,
        (user.id, (user.display_name or user.username)[:64], user.role, req.note_type,
         req.content, case_id, user.role == "admin"),
    ))


@router.delete("/api/cases/{case_id}/notes/{note_id}", status_code=204)
async def delete_note(case_id: int, note_id: int, user: User) -> Response:
    row = await db.fetch_one(
        """
        DELETE FROM case_notes n USING resolved_cases c
        WHERE n.id = %s AND n.case_id = %s AND c.id = n.case_id
          AND (%s OR (c.status = 'published' AND n.author_id = %s
                      AND (%s OR n.note_type = 'operator_tip')))
        RETURNING n.id
        """,
        (note_id, case_id, user.role == "admin", user.id, user.role == "developer"),
    )
    if row is None:
        raise HTTPException(404, "批注不存在或不可删除")
    return Response(status_code=204)


@router.post("/api/cases/{case_id}/feedback")
async def case_feedback(case_id: int, req: CaseFeedbackRequest, user: User) -> dict[str, bool]:
    confirmed = req.action == "confirm"

    def record_feedback(conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM resolved_cases WHERE id = %s AND status = 'published' FOR UPDATE",
                (case_id,),
            )
            _case_or_404(cur.fetchone())
            if req.query_log_id is not None:
                cur.execute(
                    """
                    SELECT l1_confirmed FROM query_analytics_logs
                    WHERE id = %s AND hit_case_id = %s AND user_id = %s
                    FOR UPDATE
                    """,
                    (req.query_log_id, case_id, user.id),
                )
                log = cur.fetchone()
                if log is None:
                    raise HTTPException(404, "未找到该案例对应的本人查询记录")
                if log["l1_confirmed"] is confirmed:
                    return
                cur.execute(
                    "UPDATE query_analytics_logs SET l1_confirmed = %s WHERE id = %s",
                    (confirmed, req.query_log_id),
                )
            if confirmed:
                cur.execute(
                    "UPDATE resolved_cases SET confirmed_hit_count = confirmed_hit_count + 1 WHERE id = %s",
                    (case_id,),
                )

    await db.run_in_transaction(record_feedback)
    return {"ok": True}


@router.get("/api/admin/analytics/overview")
async def analytics_overview(user: Admin, workspace_id: WorkspaceFilter = None) -> dict[str, Any]:
    scope = "WHERE workspace_id = %s" if workspace_id is not None else ""
    params = (workspace_id,) if workspace_id is not None else ()
    totals = await db.fetch_one(
        f"""
        SELECT COUNT(*) AS total_queries,
               COUNT(*) FILTER (WHERE l1_short_circuited) AS l1_hit_count,
               COUNT(*) FILTER (WHERE l1_confirmed IS TRUE) AS l1_confirmed_count,
               COUNT(*) FILTER (WHERE l1_confirmed IS FALSE OR bypass_l1) AS l1_bypass_count
        FROM query_analytics_logs {scope}
        """,
        params,
    )
    counts = await db.fetch_one(
        f"""
        SELECT COUNT(*) FILTER (WHERE status = 'published') AS published_case_count,
               COUNT(*) FILTER (WHERE status = 'pending_review') AS pending_case_count
        FROM resolved_cases {scope}
        """,
        params,
    )
    patterns = await db.fetch_all(
        f"""
        WITH logs AS (SELECT workspace_id, pattern_key, category FROM query_analytics_logs {scope})
        SELECT l.pattern_key, l.category, COUNT(*) AS count,
               MIN(c.id) IS NOT NULL AS has_case, MIN(c.id) AS case_id
        FROM logs l
        LEFT JOIN LATERAL (
            SELECT id FROM resolved_cases
            WHERE workspace_id = l.workspace_id AND pattern_key = l.pattern_key
              AND status = 'published'
            ORDER BY id LIMIT 1
        ) c ON TRUE
        GROUP BY l.pattern_key, l.category
        ORDER BY count DESC, l.pattern_key, l.category LIMIT 10
        """,
        params,
    )
    categories = await db.fetch_all(
        f"""
        SELECT category, COUNT(*) AS count FROM query_analytics_logs {scope}
        GROUP BY category ORDER BY count DESC, category
        """,
        params,
    )
    daily = await db.fetch_all(
        f"""
        SELECT (created_at AT TIME ZONE 'UTC')::date AS date, COUNT(*) AS total_queries,
               COUNT(*) FILTER (WHERE l1_short_circuited) AS l1_hit_count
        FROM query_analytics_logs {scope}
        GROUP BY date ORDER BY date
        """,
        params,
    )
    assert totals is not None and counts is not None
    return {
        **totals,
        **counts,
        "l1_interception_rate": totals["l1_hit_count"] / totals["total_queries"] if totals["total_queries"] else 0.0,
        "top_patterns": patterns,
        "category_breakdown": categories,
        "daily_trend": daily,
    }
