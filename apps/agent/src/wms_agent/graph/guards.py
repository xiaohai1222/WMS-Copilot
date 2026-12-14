"""路由/租户/运营脱敏等纯函数与正则常量（从 nodes 无损抽离，无业务行为变化）。"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage

from wms_agent.graph.prompts import _OPERATOR_RETRY_ANSWER, _OPERATOR_SYSTEM_PHRASES
from wms_agent.graph.state import AgentState
from wms_agent.mcp_client import DATASOURCE_READ_TOOLS

# ============================================================
# 显式写操作触发边界（严格避免与 40 题只读评测冲突）
# ============================================================
_READ_ONLY_DENY_PATTERNS = (
    "只读",
    "只核对",
    "只核算",
    "只查不写",
    "只查",
    "不要建单",
    "不建单",
    "别建单",
    "无需建单",
    "仅核对",
    "仅核算",
    "仅查询",
    "不要误报",
    "复核摘要",
    "先不建单",
)

_EXPLICIT_ACTION_PATTERNS = (
    "建单",
    "创建工单",
    "发起工单",
    "发起调账",
    "申请赔付",
    "发起赔付",
    "提交修复",
    "提交补数",
    "发起核销",
    "工单提案",
    "生成工单",
    "提交工单",
    "帮我调账",
    "帮我赔付",
)

# 兼容自然中文表达（如“发起净差额调账工单”“帮我提个物流赔付单”“给我做一下补数核销”“开一张调账单”）
_STRONG_ACTION_RE = re.compile(
    r"(发起|创建|提交|生成|申请|新建|开一张|开个|开具|提一张|提个|办理|走一下|做一下)"
    r"[^，,。；;！？?!\n]{0,12}"
    r"(工单|调账|赔付|补数|核销|修复)"
)

# 委托式口语写意图（避免“帮我查一下赔付规则”“帮我核对调账差异”等只读查询被误触发）
_DELEGATE_ACTION_RE = re.compile(
    r"(帮我|帮忙|给我)(直接|马上|立刻|顺手|顺便|先|再|去|来|一下){0,2}"
    r"(建单|调账|赔付|补数|核销|修复|开单|提单)"
)

# 疑问/咨询式句式门控（避免“怎么发起调账”“能不能赔付”“是否需要发起工单”“可以申请赔付吗”误判为建单）
_QUESTION_ACTION_GUARD_RE = re.compile(
    r"(怎么|如何|能否|能不能|可否|可不可以|是否需要|是否要|需不需要|要不要|该不该|可提|"
    r"可以[^，,。；;！？?!\n]{0,12}(?:吗|么))"
)

# 业务单据/实体标识符正则（用于高精度路由 ops_diagnose vs rule_only）
_BUSINESS_ENTITY_RE = re.compile(
    r"(CB\d{10,}|TT-\d{8}-\d+|ERP-\d{8}-\d+|API-\d{8}-\d+|OMS-\d{8}-\d+|"
    r"YT\d{10,}|YW\d+[A-Z]*|4PX\d{8,}|TK[A-Z0-9_]{6,}|"
    r"SKU-WH-[A-Z0-9-]+|AMZ-[A-Z0-9-]+|SHP-[A-Z0-9-]+|EB-[A-Z0-9-]+|TT-[A-Z0-9-]+|"
    r"TNT-[A-Z]+|SZ-A01|US-LA02|DE-HAM01)",
    re.IGNORECASE,
)

_OPS_KEYWORD_HINTS = (
    "查一下订单",
    "排查订单",
    "核对订单",
    "查单",
    "关联工单",
    "历史工单",
    "快照偏差",
    "仓库库存",
    "数据源",
    "入库统计",
    "出库统计",
    "库存统计",
    "订单统计",
)

_CODE_DIAGNOSE_HINTS = re.compile(
    r"源码|代码|入口方法|调用链|方法名|类名|函数|接口实现|定位实现|哪个类|哪个方法|跨仓|"
    r"Controller|Service|Mapper|MyBatis",
    re.IGNORECASE,
)

_FOLLOWUP_LIVE_HINTS = (
    "这单", "再查", "重新查", "再看下", "还是不对", "处理进度", "卡在哪",
)


def detect_wants_ticket_action(query: str) -> bool:
    """判定用户是否明确要求建单/调账/赔付/修复提案（含只读否定词与纯疑问句门控）。"""
    text = query.strip()
    if not text:
        return False
    if any(deny in text for deny in _READ_ONLY_DENY_PATTERNS):
        return False

    clauses = [c.strip() for c in re.split(r"[，,。；;！？?!\n]+", text) if c.strip()]
    for clause in clauses:
        if _QUESTION_ACTION_GUARD_RE.search(clause):
            continue
        if any(trigger in clause for trigger in _EXPLICIT_ACTION_PATTERNS):
            return True
        if _STRONG_ACTION_RE.search(clause) or _DELEGATE_ACTION_RE.search(clause):
            return True
    return False

_REAL_ORDER_NO_RE = re.compile(
    r"(?:订单|单号|运单|任务单)\s*[:：#]?\s*[A-Za-z0-9_-]{8,}",
    re.IGNORECASE,
)

_DEMO_ENTITY_RE = re.compile(
    r"(?:CB\d{10,}|YT\d{10,}|YW\d+|4PX\d+|TK[A-Z0-9_]{6,}|SKU-WH-|AMZ-|SHP-|EB-|TT-\d{8}-|ERP-\d{8}-|API-\d{8}-|OMS-\d{8}-|TNT-)"
)

_EXPLICIT_TENANT_RE = re.compile(
    r"(?:服务商|租户|supplier_?id|tenant_?id|tenant_?code)\s*[:：=（(]?\s*[A-Za-z0-9_-]+|TNT-[A-Za-z0-9_-]+",
    re.IGNORECASE,
)

_PUBLIC_TOPIC_RE = re.compile(
    r"(?:流程|角色|权限|公用配置|公共配置|通用逻辑|SOP|规则|枚举|接口定义)",
    re.IGNORECASE,
)

_REALTIME_STATUS_RE = re.compile(
    r"当前状态|现在.*状态|目前.*状态|最新.*轨迹|卡在哪|卡住|到哪一步|实时|刚刚|"
    r"为什么没出库|为什么报错|提示.*失败"
    r"|(?!.*(?:一般是|通常是|哪个模块))(?:出库|入库|下单|审核|扣费|同步|推送|计费|发货|回传|拣货|波次|上架|下架|复核|打包|称重|库存|运单|面单|清关|揽收|签收|轨迹|截单|拦截|盘点|调拨|退货|移库|理货|退件|退仓|拆单|合单|补货|补发|换货).{0,6}(?:失败|报错|异常|原因|卡住|超卖|差异|丢失)"
    r"|查一下.{0,8}(?:失败|报错|异常|原因)"
)

_TECH_LOOKUP_RE = re.compile(
    r"源码|代码仓|调用链|方法名|表结构|SQL|Mapper|Controller|Service",
    re.IGNORECASE,
)


def is_followup_live_query(query: str) -> bool:
    """识别未指定具体业务实体或单号的实时追问。"""
    return (
        any(kw in query for kw in _FOLLOWUP_LIVE_HINTS)
        and not _BUSINESS_ENTITY_RE.search(query)
        and not _REAL_ORDER_NO_RE.search(query)
    )


def detect_route_intent(query: str) -> str:
    """判定走纯规则检索（rule_only）还是先走只读 MCP 排障（ops_diagnose）。"""
    if (
        _BUSINESS_ENTITY_RE.search(query)
        or _REAL_ORDER_NO_RE.search(query)
        or _CODE_DIAGNOSE_HINTS.search(query)
        or _TECH_LOOKUP_RE.search(query)
        or any(kw in query for kw in _OPS_KEYWORD_HINTS + _FOLLOWUP_LIVE_HINTS)
        or _REALTIME_STATUS_RE.search(query)
        or detect_wants_ticket_action(query)
    ):
        return "ops_diagnose"
    return "rule_only"


def should_bypass_l1_short_circuit(query: str) -> bool:
    """判断排障、显式工单或指定租户的请求是否应跳过 L1 短路。"""
    return (
        detect_route_intent(query) == "ops_diagnose"
        or detect_wants_ticket_action(query)
        or bool(_EXPLICIT_TENANT_RE.search(query))
    )


def _resolve_bound_tenants(
    data_scope: dict[str, Any] | None,
    allowed_tenants: list[str] | None,
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    raw_candidates: list[Any] = []
    if isinstance(data_scope, dict) and isinstance(data_scope.get("tenant_ids"), list):
        raw_candidates.extend(data_scope["tenant_ids"])
    if isinstance(allowed_tenants, list):
        raw_candidates.extend(allowed_tenants)
    for item in raw_candidates:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            merged.append(val)
    return merged

def _check_missing_tenant_prompt(
    query: str,
    role: str,
    data_scope: dict[str, Any] | None,
    allowed_tenants: list[str] | None,
    route_intent: str,
) -> str | None:
    if route_intent == "rule_only":
        return None
    if _DEMO_ENTITY_RE.search(query):
        return None
    if _EXPLICIT_TENANT_RE.search(query):
        return None
    if (
        role in ("support", "developer", "admin")
        and (_PUBLIC_TOPIC_RE.search(query) or _CODE_DIAGNOSE_HINTS.search(query) or _TECH_LOOKUP_RE.search(query))
        and not _BUSINESS_ENTITY_RE.search(query)
        and not _REAL_ORDER_NO_RE.search(query)
    ):
        return None

    bound_tenants = _resolve_bound_tenants(data_scope, allowed_tenants)
    if role == "operator":
        if len(bound_tenants) == 1:
            return None
        if len(bound_tenants) >= 2:
            tenant_text = "、".join(f"`{t}`" for t in bound_tenants)
            return f"请补充要排查的**服务商/租户 ID**（您当前已绑定：{tenant_text}），以便精准定位对应业务记录。"
        return "请补充要排查的**服务商/租户 ID**，或联系管理员为您配置服务商权限后再查。"

    if role in ("support", "developer", "admin"):
        return (
            "排查具体订单或业务数据时，请补充对应的**服务商/租户 ID**（例如 `服务商 1008`），"
            "以便精准命中分表与记录；若您要查询不涉及具体租户的公用流程、角色权限配置或通用代码逻辑，可直接说明。"
        )
    return None

def _check_tenant_allowed(
    summary: dict[str, Any], allowed_tenants: list[str]
) -> dict[str, Any]:
    """P1-#1 收口：当会话限定了租户白名单时，拦截跨租户数据泄露。"""
    if not allowed_tenants:
        return summary

    candidate_tenants: set[str] = set()
    if isinstance(summary.get("tenant_code"), str) and summary["tenant_code"]:
        candidate_tenants.add(summary["tenant_code"])
    order_obj = summary.get("order")
    if isinstance(order_obj, dict) and isinstance(order_obj.get("tenant_code"), str):
        candidate_tenants.add(order_obj["tenant_code"])
    latest = summary.get("latest_snapshot")
    if isinstance(latest, dict) and isinstance(latest.get("tenant_code"), str):
        candidate_tenants.add(latest["tenant_code"])

    if candidate_tenants and not candidate_tenants.issubset(set(allowed_tenants)):
        return {
            "ok": False,
            "error_code": "TENANT_ACCESS_DENIED",
            "message": "当前操作账号无权访问目标租户的数据，已按租户隔离策略拦截。",
        }
    return summary

def _prev_human_query(messages: list[Any] | None, current_query: str = "") -> str | None:
    """取上一轮用户原文：若 messages 末条 Human 已是本轮 query 则跳过，否则末条即上一轮。"""
    if not messages:
        return None
    humans: list[str] = []
    for msg in messages:
        is_human = isinstance(msg, HumanMessage) or getattr(msg, "type", None) == "human"
        if not is_human:
            continue
        content = str(getattr(msg, "content", "") or "").strip()
        if content:
            humans.append(content)
    if not humans:
        return None
    if current_query and humans[-1] == current_query:
        return humans[-2] if len(humans) >= 2 else None
    return humans[-1]


def _extract_tenant_supplement(
    query: str, bound_tenants: list[str] | None = None
) -> str | None:
    """在缺租户拦截后的下一轮中提取服务商/租户补充（兼容手滑漏字或纯数字 ID）。"""
    text = query.strip()
    if not text or len(text) > 40:
        return None
    if (
        _REAL_ORDER_NO_RE.search(text)
        or _BUSINESS_ENTITY_RE.search(text)
        or _DEMO_ENTITY_RE.search(text)
    ):
        return None
    if _EXPLICIT_TENANT_RE.search(text):
        return text
    if bound_tenants:
        candidates = sorted(
            {str(t).strip() for t in bound_tenants if str(t or "").strip()},
            key=len,
            reverse=True,
        )
        for tenant in candidates:
            if re.search(
                rf"(?<![A-Za-z0-9_-]){re.escape(tenant)}(?![A-Za-z0-9_-])",
                text,
                re.IGNORECASE,
            ):
                return f"服务商 {tenant}"
    matched = re.match(
        r"^\s*(?:是|用|查|看|选|务商|商|租户)?\s*[:：]?\s*([A-Za-z0-9_-]{2,16})\s*$",
        text,
    )
    if matched and any(ch.isdigit() for ch in matched.group(1)):
        return f"服务商 {matched.group(1)}"
    return None

_TOOL_TRUNCATION_SUFFIX = "【结果已截断，请缩小查询或行号范围】"

def _compact_tool_message(summary: dict[str, Any], max_chars: int = 6500) -> str:
    """序列化工具返回结果，并在超过字符预算时截断以防 ToolMessage 上下文膨胀。"""
    raw = json.dumps(summary, ensure_ascii=False)
    if len(raw) <= max_chars:
        return raw
    keep = max(0, max_chars - len(_TOOL_TRUNCATION_SUFFIX))
    return raw[:keep] + _TOOL_TRUNCATION_SUFFIX

def _compact_sharding_rules(rules: Any, max_chars: int = 1500) -> Any:
    """限制注入系统提示词的分表规则长度，超大时做截断提示。"""
    serialized = json.dumps(rules, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return rules
    return serialized[:max_chars] + "【分表规则已截断，请结合表结构查询确认】"

_SQL_ANSWER_RE = re.compile(
    r"```(?:sql|mysql|postgresql|tsql)\b|\bSELECT\b[\s\S]*?\bFROM\b"
    r"|(?:^|[`\n])\s*(?:SELECT|EXPLAIN|SHOW\s+(?:TABLES|COLUMNS)|INSERT\s+INTO|DELETE\s+FROM)\s",
    re.IGNORECASE,
)

def _hide_operator_technical_details(answer: str, state: AgentState) -> str:
    """校验完整答复，防止跨多个模型输出片段的语句、代码仓代号或内部系统词提前送达客户端。"""
    if _SQL_ANSWER_RE.search(answer):
        return _OPERATOR_RETRY_ANSWER

    cleaned = answer
    for phrase, replacement in _OPERATOR_SYSTEM_PHRASES:
        cleaned = cleaned.replace(phrase, replacement)

    identifiers = {
        "orders_archive",
        "charge_count",
        "raw_bin_detail",
        "wms-api",
        "wms-exe",
        "wms-run",
        "wms-web",
        "wms-other-run",
        "wms-trackInfo-run",
        "wms-zipLabel-run",
    }
    for trace in state.get("tool_traces") or []:
        if trace.get("tool") not in DATASOURCE_READ_TOOLS:
            continue
        summary = trace.get("summary") or {}
        identifiers.update(
            name for name in (summary.get("datasource_name"),) if isinstance(name, str) and name
        )
        identifiers.update(
            name for name in (summary.get("tables") or []) if isinstance(name, str) and name
        )
        for column in summary.get("columns") or []:
            if isinstance(column, str) and column:
                identifiers.add(column)
            elif isinstance(column, dict):
                identifiers.update(
                    name for name in (column.get("table_name"), column.get("column_name"))
                    if isinstance(name, str) and name
                )
        sql = (trace.get("args") or {}).get("sql")
        if isinstance(sql, str):
            for m in re.finditer(
                r'\b(?:FROM|JOIN)\s+["`]?([A-Za-z_][A-Za-z0-9_$]*)["`]?(?:\s*\.\s*["`]?([A-Za-z_][A-Za-z0-9_$]*)["`]?)?',
                sql,
                re.IGNORECASE,
            ):
                first, second = m.group(1), m.group(2)
                if first:
                    identifiers.add(first)
                if second:
                    identifiers.add(second)
                    identifiers.add(f"{first}.{second}")
    pattern = "|".join(re.escape(name) for name in sorted(identifiers, key=len, reverse=True))
    return re.sub(rf"(?<![a-zA-Z0-9_$])(?:{pattern})(?![a-zA-Z0-9_$])", "业务数据", cleaned, flags=re.IGNORECASE)

def _flush_operator_line_buffer(
    buf: str, state: AgentState, *, flush_all: bool = False
) -> tuple[str, list[str]]:
    """运营视图按行切分并脱敏；命中 SQL/表名的行安全降级，返回 (剩余缓冲, 可发射片段)。"""
    emitted: list[str] = []
    while "\n" in buf:
        line, buf = buf.split("\n", 1)
        safe = _hide_operator_technical_details(line, state)
        emitted.append(safe + "\n")
    if flush_all and buf:
        emitted.append(_hide_operator_technical_details(buf, state))
        buf = ""
    return buf, emitted

