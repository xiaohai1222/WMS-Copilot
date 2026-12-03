"""网关层可信操作人身份与租户范围校验（P1-#1 收口：绝不信任请求体伪造的 approved_by）。"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request

from wms_agent.config import settings


@dataclass(slots=True)
class VerifiedOperator:
    """经网关鉴权解析后的可信操作主体。"""

    operator_id: str
    allowed_tenants: list[str] = field(default_factory=list)
    auth_source: str = "default_local"


async def get_verified_operator(request: Request) -> VerifiedOperator:
    """从受信任请求头或服务端默认配置解析操作人身份与租户白名单。

    安全规则：
    - 彻底忽略客户端 JSON Body 中的 approved_by；
    - 当服务端配置了 MCP_INTERNAL_AUTH_TOKEN 且调用方试图通过 X-WMS-Operator-Id /
      X-WMS-Allowed-Tenants 声明自定义身份时，必须携带匹配的 X-WMS-Gateway-Token，否则 401 拦截；
    - 本地单机演示未传自定义头时，返回服务端受控的默认演示主体。
    """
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
    )


def verify_resume_authorization(
    *,
    pending_action: dict[str, Any] | None,
    submitted_payload: dict[str, Any] | None,
    operator: VerifiedOperator,
) -> tuple[bool, str, str]:
    """核验人工审批恢复请求的合法性（防篡改租户/单号、防越权审批）。

    返回 (ok, error_code, error_message)。
    """
    if not pending_action or not isinstance(pending_action.get("payload"), dict):
        return (
            False,
            "NO_PENDING_APPROVAL",
            "当前会话没有处于挂起等待审批的工单提案，请勿重复提交审批。",
        )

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
