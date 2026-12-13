"""网关层多账号 JWT 鉴权（严格拒绝失效凭证 + token_version 撤销）与 V1.0 可信操作人向后兼容模块。"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, HTTPException, Request

from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.security import decode_access_token

ACCESS_TOKEN_COOKIE_NAME = "wms_access_token"


def normalize_data_scope(raw: Any) -> dict[str, Any]:
    """规范化授权范围，兼容单个旧租户 ID，保留业务 ID 的原始大小写。"""
    scope = raw if isinstance(raw, dict) else {}
    scope_type = str(scope.get("scope_type") or "all").strip().lower()
    normalized: dict[str, Any] = {
        "scope_type": scope_type if scope_type in ("all", "warehouse", "seller") else "all"
    }
    for field_name in ("tenant_ids", "warehouse_ids", "seller_ids"):
        values = scope.get(field_name)
        ids = list(values) if isinstance(values, list) else []
        if field_name == "tenant_ids":
            ids.append(scope.get("tenant_id"))
        normalized[field_name] = list(dict.fromkeys(
            str(value).strip() for value in ids
            if type(value) in (str, int) and str(value).strip()
        ))
    return normalized


@dataclass(slots=True)
class AuthenticatedUser:
    """已通过 JWT 验签、token_version 核验并经数据库确认活跃的登录账号。"""

    id: int
    username: str
    display_name: str
    role: str
    is_active: bool
    allowed_tenants: list[str] = field(default_factory=list)
    created_at: str = ""
    token_version: int = 1
    data_scope: dict[str, Any] = field(default_factory=lambda: normalize_data_scope(None))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "is_active": self.is_active,
            "allowed_tenants": list(self.allowed_tenants),
            "data_scope": self.data_scope,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class VerifiedOperator:
    """经网关鉴权解析后的可信操作主体（兼容 V1.0 网关头与 V2.1 多账号登录态）。"""

    operator_id: str
    allowed_tenants: list[str] = field(default_factory=list)
    auth_source: str = "default_local"
    user_id: int | None = None
    role: str = "operator"
    data_scope: dict[str, Any] = field(default_factory=lambda: normalize_data_scope(None))


def normalize_tenants(raw: Any) -> list[str]:
    """将数据库 JSONB 或列表形式的租户白名单规范化为大写去重列表。"""
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        val = str(item or "").strip().upper()
        if val and val not in seen:
            seen.add(val)
            result.append(val)
    return result


def row_to_authenticated_user(row: dict[str, Any]) -> AuthenticatedUser:
    data_scope = normalize_data_scope(row.get("data_scope"))
    if not data_scope["tenant_ids"]:
        data_scope["tenant_ids"] = normalize_tenants(row.get("allowed_tenants"))
    return AuthenticatedUser(
        id=int(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        is_active=bool(row["is_active"]),
        allowed_tenants=normalize_tenants(row.get("allowed_tenants")),
        created_at=str(row.get("created_at") or ""),
        token_version=int(row.get("token_version", 1) or 1),
        data_scope=data_scope,
    )


def _inspect_request_credentials(request: Request) -> tuple[bool, str | None]:
    """检测请求是否携带认证凭证（Authorization 头或 wms_access_token Cookie）。

    返回 (has_any_credential, extracted_token)。
    只要请求携带了任意认证头/Cookie（哪怕格式损坏），has_any_credential 即为 True，
    严禁静默降级为匿名主体。
    """
    raw_auth = (request.headers.get("Authorization") or "").strip()
    if raw_auth:
        scheme, _, token = raw_auth.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return True, token.strip()
        return True, None

    raw_cookie = (request.cookies.get(ACCESS_TOKEN_COOKIE_NAME) or "").strip()
    if raw_cookie:
        return True, raw_cookie

    return False, None


async def _resolve_user_from_token(token: str | None) -> AuthenticatedUser | None:
    """验签 JWT 并查库核验账号存在、处于活跃态且 token_version 匹配。"""
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        return None
    try:
        user_id = int(payload["sub"])
        token_tv = int(payload.get("tv", -1))
    except (ValueError, TypeError):
        return None
    if user_id <= 0 or token_tv <= 0:
        return None

    row = await db.fetch_one(
        """
        SELECT id, username, display_name, role, is_active, allowed_tenants, created_at, token_version, data_scope
        FROM users
        WHERE id = %s
        LIMIT 1
        """,
        (user_id,),
    )
    if not row or not bool(row.get("is_active")):
        return None
    db_tv = int(row.get("token_version", 1) or 1)
    if token_tv != db_tv:
        return None
    return row_to_authenticated_user(row)


async def get_optional_current_user(request: Request) -> AuthenticatedUser | None:
    """解析当前登录用户。

    P0-01 安全红线：
    - 若请求完全未携带 Authorization 头且未携带 wms_access_token Cookie -> 返回 None；
    - 只要请求携带了任意认证凭证，但验签失败/过期/账号被停用/token_version 已被撤销 ->
      立即抛出 HTTP 401，绝不静默降级为匿名/默认操作人！
    """
    cached = getattr(request.state, "_wms_current_user_loaded", False)
    if cached:
        err = getattr(request.state, "_wms_auth_error", None)
        if err is not None:
            raise err
        return getattr(request.state, "_wms_current_user", None)

    has_cred, token = _inspect_request_credentials(request)
    if not has_cred:
        request.state._wms_current_user_loaded = True
        request.state._wms_current_user = None
        request.state._wms_auth_error = None
        return None

    user = await _resolve_user_from_token(token)
    if user is None:
        exc = HTTPException(
            status_code=401,
            detail={
                "code": "INVALID_OR_EXPIRED_TOKEN",
                "message": "登录凭证无效、已过期或已撤销，请重新登录。",
            },
        )
        request.state._wms_current_user_loaded = True
        request.state._wms_current_user = None
        request.state._wms_auth_error = exc
        raise exc

    request.state._wms_current_user_loaded = True
    request.state._wms_current_user = user
    request.state._wms_auth_error = None
    return user


async def try_resolve_user_without_raising(request: Request) -> AuthenticatedUser | None:
    """仅用于 /api/auth/logout：尝试识别当前有效用户以便撤销 token_version，凭证已失效时不阻断清 Cookie。"""
    has_cred, token = _inspect_request_credentials(request)
    if not has_cred or not token:
        return None
    return await _resolve_user_from_token(token)


async def require_current_user(request: Request) -> AuthenticatedUser:
    """强制要求有效活跃登录用户，否则返回 401。"""
    user = await get_optional_current_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "UNAUTHORIZED", "message": "未登录或登录凭证已失效，请重新登录。"},
        )
    return user


async def require_admin_user(
    user: AuthenticatedUser = Depends(require_current_user),
) -> AuthenticatedUser:
    """强制要求系统管理员角色（role == 'admin'），否则返回 403。"""
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={"code": "ADMIN_REQUIRED", "message": "仅系统管理员（admin）有权访问管理后台接口。"},
        )
    return user


_ADMIN_CHAT_FORBIDDEN_DETAIL = {
    "code": "ADMIN_CHAT_FORBIDDEN",
    "message": "超管账号仅用于后台管理，不可使用对话功能。",
}


async def require_chat_user(
    user: AuthenticatedUser = Depends(require_current_user),
) -> AuthenticatedUser:
    """对话类接口：要求登录且角色非 admin，超管返回 403 ADMIN_CHAT_FORBIDDEN。"""
    if user.role == "admin":
        raise HTTPException(status_code=403, detail=dict(_ADMIN_CHAT_FORBIDDEN_DETAIL))
    return user


async def get_optional_chat_user(request: Request) -> AuthenticatedUser | None:
    """对话类接口（兼容 V1.0 匿名）：未登录返回 None；已登录 admin 返回 403。"""
    user = await get_optional_current_user(request)
    if user is not None and user.role == "admin":
        raise HTTPException(status_code=403, detail=dict(_ADMIN_CHAT_FORBIDDEN_DETAIL))
    return user


async def get_verified_operator(request: Request) -> VerifiedOperator:
    """解析可信操作主体：优先采信有效 JWT 登录账号；携带失效凭证直接 401 绝不降级；未带凭证时退回 V1.0 兼容逻辑。"""
    user = await get_optional_current_user(request)
    if user is not None:
        return VerifiedOperator(
            operator_id=user.username,
            allowed_tenants=list(user.allowed_tenants),
            auth_source="jwt_user",
            user_id=user.id,
            role=user.role,
            data_scope=user.data_scope,
        )

    hdr_operator = (request.headers.get("X-WMS-Operator-Id") or "").strip()
    hdr_tenants = (request.headers.get("X-WMS-Allowed-Tenants") or "").strip()
    hdr_token = (request.headers.get("X-WMS-Gateway-Token") or "").strip()

    expected_token = settings.mcp_internal_auth_token.strip()
    if (hdr_operator or hdr_tenants) and expected_token:
        if not hdr_token or not hmac.compare_digest(hdr_token, expected_token):
            raise HTTPException(
                status_code=401,
                detail="缺少或无效的网关身份凭证（X-WMS-Gateway-Token），禁止伪造操作人或租户上下文。",
            )

    operator_id = hdr_operator or settings.trusted_default_operator
    allowed_tenants = [
        t.strip().upper()
        for t in hdr_tenants.split(",")
        if t.strip()
    ]
    auth_source = "gateway_header" if (hdr_operator or hdr_tenants) else "default_local"
    return VerifiedOperator(
        operator_id=operator_id,
        allowed_tenants=allowed_tenants,
        auth_source=auth_source,
        user_id=None,
        role="operator",
        data_scope=normalize_data_scope({"tenant_ids": allowed_tenants}),
    )


def verify_resume_authorization(
    *,
    pending_action: dict[str, Any] | None,
    submitted_payload: dict[str, Any] | None,
    operator: VerifiedOperator,
    submitted_action_id: str | None = None,
) -> tuple[bool, str, str]:
    """核验人工审批恢复请求的合法性（防篡改租户/单号、防越权审批）。"""
    if not pending_action or not isinstance(pending_action.get("payload"), dict):
        return (
            False,
            "NO_PENDING_APPROVAL",
            "当前会话没有处于挂起等待审批的工单提案，请勿重复提交审批。",
        )

    if (
        pending_action.get("action_id")
        and submitted_action_id is not None
        and str(submitted_action_id).strip() != str(pending_action["action_id"]).strip()
    ):
        return False, "ACTION_ID_MISMATCH", "审批提案已变更或失效，请刷新后重新确认。"

    auth_payload = pending_action["payload"]
    auth_tenant = str(auth_payload.get("tenant_code") or "").strip().upper()
    auth_order = auth_payload.get("order_no")

    # 1. 核验操作人租户范围白名单
    if operator.allowed_tenants and auth_tenant not in operator.allowed_tenants:
        return (
            False,
            "TENANT_ACCESS_DENIED",
            f"当前审批账号 [{operator.operator_id}] 无权审批租户 [{auth_tenant}] 的工单。",
        )

    # 2. 防止客户端在 edit/approve 时篡改权威 order_no 或 tenant_code（跨租户/跨单偷梁换柱）
    if submitted_payload:
        sub_tenant = submitted_payload.get("tenant_code")
        if sub_tenant is not None and str(sub_tenant).strip().upper() != auth_tenant:
            return (
                False,
                "TENANT_TAMPERED",
                f"禁止篡改工单归属租户（权威租户为 {auth_tenant}，提交为 {sub_tenant}）。",
            )
        sub_order = submitted_payload.get("order_no")
        if sub_order is not None and auth_order is not None and str(sub_order).strip() != str(auth_order):
            return (
                False,
                "ORDER_TAMPERED",
                f"禁止篡改工单关联订单号（权威单号为 {auth_order}，提交为 {sub_order}）。",
            )

    return True, "", ""
