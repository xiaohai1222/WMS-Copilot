"""路由/租户/运营脱敏等纯函数与正则常量（含确定性快路径与出口权限校正）。"""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage

from wms_agent.graph.prompts import _OPERATOR_RETRY_ANSWER, _OPERATOR_SYSTEM_PHRASES
from wms_agent.graph.state import AgentState
from wms_agent.mcp_client import CODE_READ_TOOLS, DATASOURCE_READ_TOOLS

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

_CODE_FLOW_QUERY_RE = re.compile(
    r"业务流程|整体流程|完整流程|主流程|核心流程|处理流程|执行流程|"
    r"怎么走的|怎么流转|如何流转|状态流转|怎么实现|如何实现|实现逻辑|代码逻辑|底层逻辑|"
    r"怎么计算|如何计算|怎么估算|如何估算|计算逻辑|估算逻辑|"
    r"调用链路|完整链路|链路|时序|交互流程|"
    r"前端|后端|调接口|调用接口|请求接口|哪个接口|接口路径|哪张表|落库|写库|路由|组件|"
    r"(?:页面|待审单|列表页|弹窗|按钮|点击)[^，,。；;！？?!\n]{0,16}"
    r"(?:接口|状态|逻辑|流程|触发|怎么改|如何改|更新|调用|请求)",
    re.IGNORECASE,
)

_CODE_FLOW_RULE_EXCLUDE_RE = re.compile(
    r"赔付标准|理赔公式|赔付规则|收费标准|费率标准|账单规则|计费规则|模拟规则|SOP|违约金|免责条款",
    re.IGNORECASE,
)


def is_code_flow_query(query: str) -> bool:
    """识别询问系统业务流程、状态流转或计算实现逻辑（非纯规章标准且无具体单号）的查询。"""
    text = (query or "").strip()
    if not text:
        return False
    if _BUSINESS_ENTITY_RE.search(text) or _REAL_ORDER_NO_RE.search(text):
        return False
    if _CODE_FLOW_RULE_EXCLUDE_RE.search(text):
        return False
    return bool(_CODE_FLOW_QUERY_RE.search(text))


_FAST_ROUTE_REASONS = {
    "ops_diagnose": "命中明确单号或实时排障意图",
    "code_flow": "命中明确技术代码检索意图",
    "rule_only": "命中明确业务规章咨询意图",
}

DEFAULT_CLARIFY_PROMPT = (
    "为了更准确地帮你排查，请补充具体订单号/服务商编号，或说明你想查询的页面功能与业务场景。"
)


def _fast_route(route: str) -> dict[str, Any]:
    return {
        "route": route,
        "source": "fast_path",
        "confidence": 1.0,
        "reason": _FAST_ROUTE_REASONS[route],
    }


_FULL_TABLE_SCAN_RE = re.compile(
    r"全表\s*(?:扫描|统计|查询|检索|汇总|遍历)|(?:查(?:询)?|扫描|统计|遍历|导出)\s*全表|"
    r"不加(?:任何)?条件|不限(?:制)?(?:查询|返回)?条数|无条数限制|"
    r"无条件(?:扫描|统计|查询|查|拉取|导出)|"
    r"(?:统计|查询|扫描|拉取|导出|查)\s*(?:所有|全部)(?:的)?(?:订单|库存|运单|入库单|出库单|状态|记录|数据)|"
    r"(?:所有|全部)(?:状态分布|记录)\s*(?:统计|汇总)"
)
_FULL_TABLE_SCOPE_EXEMPT_RE = re.compile(
    r"(?:最近|近)\s*\d+\s*天|限定.{0,12}(?:天|小时|范围|条件)|(?:今天|昨日|昨天|本月|本周)"
)
_LIVE_DATA_ACTION_RE = re.compile(
    r"tb_[a-z0-9_]+|(?:帮我|给我|请|再|重新)查|查(?:询)?(?:一下|下|订单|库存|运单|数据表)|"
    r"查查|查单|拉取|导出(?:订单|库存|运单|数据|报表|全部|所有)|统计(?:一下|下|订单|库存)|调取|检索一下",
    re.IGNORECASE,
)
_SYSTEM_MECHANISM_RE = re.compile(
    r"系统机制|安全护栏|护栏规则|查询规则|状态说明|"
    r"(?:系统|数据库查询|查询受限|查询失败|未执行|查询状态|安全限制|护栏)"
    r".{0,60}(?:说明|提示|告知|解释|展示|显示|反馈|回答|回复|处理|拦截|规则|机制|含义|什么意思)|"
    r"(?:如何|怎么|为什么).{0,20}(?:提示|说明|解释|展示|触发|拦截).{0,20}(?:查询状态|受限|护栏|全表)",
    re.DOTALL,
)


def is_full_table_scan_request(query: str) -> bool:
    if not _FULL_TABLE_SCAN_RE.search(query):
        return False
    if (
        _FULL_TABLE_SCOPE_EXEMPT_RE.search(query)
        and not re.search(r"全表\s*扫描|不加(?:任何)?条件|不限(?:制)?(?:查询|返回)?条数|无条数限制", query)
    ):
        return False
    return True


def is_pure_system_mechanism_query(query: str) -> bool:
    is_meta_intercept_q = bool(
        re.search(r"(?:为什么|为何|怎么|如何).{0,12}(?:拦截|禁止|拒绝|提示).{0,12}全表", query)
    )
    return bool(
        _SYSTEM_MECHANISM_RE.search(query)
        and not _CODE_FLOW_RULE_EXCLUDE_RE.search(query)
        and not _REAL_ORDER_NO_RE.search(query)
        and not _BUSINESS_ENTITY_RE.search(query)
        and not _DEMO_ENTITY_RE.search(query)
        and (is_meta_intercept_q or not is_full_table_scan_request(query))
        and not _LIVE_DATA_ACTION_RE.search(query)
    )


def classify_fast_route(
    query: str,
    *,
    role: str,
    has_active_repos: bool,
    has_datasources: bool,
    has_kb_docs: bool,
) -> dict[str, Any] | None:
    """确定性快路径。口语或信号冲突时返回 None，交给 Layer 2 语义路由。"""
    # 数据源与知识库是否就绪不改快路径判据，只在出口权限校正时使用。
    del has_datasources, has_kb_docs
    if is_pure_system_mechanism_query(query):
        return _fast_route("rule_only")
    if is_full_table_scan_request(query):
        return _fast_route("ops_diagnose")

    has_entity_or_order = bool(
        _BUSINESS_ENTITY_RE.search(query) or _REAL_ORDER_NO_RE.search(query)
    )
    has_rule_exclude = bool(_CODE_FLOW_RULE_EXCLUDE_RE.search(query))
    has_strong_tech = bool(
        _CODE_DIAGNOSE_HINTS.search(query) or _TECH_LOOKUP_RE.search(query)
    )
    has_ops_or_live = bool(
        any(kw in query for kw in _OPS_KEYWORD_HINTS + _FOLLOWUP_LIVE_HINTS)
        or _REALTIME_STATUS_RE.search(query)
        or detect_wants_ticket_action(query)
    )

    if has_entity_or_order and has_rule_exclude:
        return None
    if has_entity_or_order or has_ops_or_live:
        return _fast_route("ops_diagnose")
    if (
        has_strong_tech
        and not has_entity_or_order
        and role in ("admin", "developer")
        and has_active_repos
    ):
        return _fast_route("code_flow")
    if (
        (has_rule_exclude or re.search(r"一般是|通常是|哪个模块|什么规则|怎么规定", query))
        and not has_entity_or_order
        and not has_ops_or_live
    ):
        return _fast_route("rule_only")
    return None


def enforce_route_permissions(
    raw_route: str,
    *,
    role: str,
    has_active_repos: bool,
    has_datasources: bool,
    has_kb_docs: bool,
    query: str,
    clarify_question: str | None = None,
) -> dict[str, Any]:
    """全出口统一权限校正。无代码仓或无读码权限时严禁落入 code_only。"""
    can_access_code = role in ("admin", "developer")
    if raw_route == "clarify":
        prompt = (clarify_question or "").strip() or DEFAULT_CLARIFY_PROMPT
        return {
            "route_intent": "rule_only",
            "diagnose_mode": "full",
            "clarify_prompt": prompt,
        }
    if raw_route == "code_flow":
        if can_access_code and has_active_repos:
            return {
                "route_intent": "ops_diagnose",
                "diagnose_mode": "code_only",
                "clarify_prompt": None,
            }
        has_live_target = bool(
            _BUSINESS_ENTITY_RE.search(query)
            or _REAL_ORDER_NO_RE.search(query)
            or _REALTIME_STATUS_RE.search(query)
        )
        if has_datasources and has_live_target:
            return {
                "route_intent": "ops_diagnose",
                "diagnose_mode": "full",
                "clarify_prompt": None,
            }
        if role in ("operator", "support") and re.search(
            r"源码|源代码|代码贴|贴代码|方法体|贴给我|代码实现", query
        ):
            return {
                "route_intent": "rule_only",
                "diagnose_mode": "full",
                "clarify_prompt": (
                    "当前账号角色不支持直接查阅或输出系统源码；如需排查具体订单或业务异常，"
                    "请提供服务商 ID 与单号，我会为您核查业务数据并在必要时生成转研发排查单。"
                ),
            }
        if has_kb_docs:
            return {
                "route_intent": "rule_only",
                "diagnose_mode": "full",
                "clarify_prompt": None,
            }
        return {
            "route_intent": "rule_only",
            "diagnose_mode": "full",
            "clarify_prompt": DEFAULT_CLARIFY_PROMPT,
        }
    if raw_route == "ops_diagnose":
        return {
            "route_intent": "ops_diagnose",
            "diagnose_mode": "full",
            "clarify_prompt": None,
        }
    return {
        "route_intent": "rule_only",
        "diagnose_mode": "full",
        "clarify_prompt": None,
    }


_FOLLOWUP_RESET_RE = re.compile(
    r"换个单|换一单|不是这单|不是这个|别的订单|另一个订单|换一家|换个服务商|"
    r"另一个服务商|别的租户|换个租户|不要查这个|换个订单|另一个租户|别的服务商"
)


def is_followup_live_query(query: str) -> bool:
    """识别未指定具体业务实体或单号的实时追问。"""
    return (
        len(query) <= 80
        and any(kw in query for kw in _FOLLOWUP_LIVE_HINTS)
        and not _FOLLOWUP_RESET_RE.search(query)
        and not _EXPLICIT_TENANT_RE.search(query)
        and not is_full_table_scan_request(query)
        and not is_pure_system_mechanism_query(query)
        and not _DEMO_ENTITY_RE.search(query)
        and not _BUSINESS_ENTITY_RE.search(query)
        and not _REAL_ORDER_NO_RE.search(query)
    )


def detect_route_intent(query: str) -> str:
    """判定走纯规则检索（rule_only）还是先走只读 MCP 排障（ops_diagnose）。"""
    if is_pure_system_mechanism_query(query):
        return "rule_only"
    if is_full_table_scan_request(query):
        return "ops_diagnose"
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

_PUBLIC_LOG_OR_WAREHOUSE_RE = re.compile(
    r"(?:tb_apilog(?:_extend)?|tb_cheap_shipfee_log|tb_jt_api_log|tb_warehouse"
    r"|日志库|接口日志|极兔日志|运费试算日志|仓库时区|仓库\s*\d+)",
    re.IGNORECASE,
)
_TENANT_DOC_ENTITY_RE = re.compile(
    r"(?:订单|入库单|出库单|调拨单|运单|账单|费用|SKU|库存)",
    re.IGNORECASE,
)

def _check_missing_tenant_prompt(
    query: str,
    role: str,
    data_scope: dict[str, Any] | None,
    allowed_tenants: list[str] | None,
    route_intent: str,
    *,
    diagnose_mode: str = "full",
) -> str | None:
    if is_pure_system_mechanism_query(query):
        return None
    if is_full_table_scan_request(query):
        return "千万级分表安全护栏禁止无条件全表扫描。请提供服务商/租户 ID 并限定查询范围。"
    if diagnose_mode == "code_only":
        return None
    if route_intent == "rule_only":
        return None
    if _DEMO_ENTITY_RE.search(query):
        return None
    if _EXPLICIT_TENANT_RE.search(query):
        return None
    if (
        role in ("support", "developer", "admin")
        and (
            _PUBLIC_TOPIC_RE.search(query)
            or _CODE_DIAGNOSE_HINTS.search(query)
            or _TECH_LOOKUP_RE.search(query)
            or is_code_flow_query(query)
        )
        and not _BUSINESS_ENTITY_RE.search(query)
        and not _REAL_ORDER_NO_RE.search(query)
    ):
        return None

    bound_tenants = _resolve_bound_tenants(data_scope, allowed_tenants)
    if (
        role in ("support", "developer", "admin")
        and not bound_tenants
        and _PUBLIC_LOG_OR_WAREHOUSE_RE.search(query)
        and not _REAL_ORDER_NO_RE.search(query)
        and not _TENANT_DOC_ENTITY_RE.search(query)
    ):
        return None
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


_TENANT_MEASURE_GUARD_RE = re.compile(
    r"\d+\s*(?:条|个|家|单|件|箱|次|元|块|天|小时|分钟|秒|%|折|倍)"
)

_TENANT_SUPPLEMENT_ANCHOR_RE = re.compile(
    r"^\s*(?:服务商(?:是|为)?|服务(?:是|为)?|租户(?:是|为)?|supplier(?:_?id)?|tenant(?:_?id|_?code)?|是|用|查|看|选|务商|商)\s*[:：=（(]?\s*([A-Za-z0-9_-]{2,24})[）)]?\s*$",
    re.IGNORECASE,
)


def _extract_tenant_supplement(
    query: str, bound_tenants: list[str] | None = None, allow_bare_digits: bool = False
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
    # 量词防护前置到 bound_tenants 之前（避免“1008条规则”被误吞）
    if _TENANT_MEASURE_GUARD_RE.search(text):
        return None
    if text.isdigit():
        if allow_bare_digits and re.fullmatch(r"[0-9]{3,6}", text):
            return f"服务商 {text}"
        return None
    # 禁用有歧义的裸 `id 1008`
    if re.match(r"^\s*id\s*[:：=]?\s*[A-Za-z0-9_-]+\s*$", text, re.IGNORECASE):
        return None
    if _EXPLICIT_TENANT_RE.search(text):
        m_exp = re.search(
            r"(?:服务商|租户|supplier_?id|tenant_?id|tenant_?code)\s*[:：=（(]?\s*([A-Za-z0-9_-]+)|(TNT-[A-Za-z0-9_-]+)",
            text,
            re.IGNORECASE,
        )
        if m_exp:
            tid = (m_exp.group(1) or m_exp.group(2) or "").strip()
            if tid:
                return f"服务商 {tid}"
    if bound_tenants and not re.match(r"^(?:在\s*)?[0-9]+\s*/", text):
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
    matched = _TENANT_SUPPLEMENT_ANCHOR_RE.match(text)
    if matched and any(ch.isdigit() for ch in matched.group(1)):
        return f"服务商 {matched.group(1)}"
    return None


_SLASH_ORDER_RE = re.compile(
    r"(?:在\s*)?([0-9]{4,6})\s*/\s*"
    r"(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*[0-9])([A-Za-z0-9]{8,})"
)
_SLOT_ORDER_RE = re.compile(
    r"\b(CB\d{10,}|TT-\d{8}-\d+|ERP-\d{8}-\d+|API-\d{8}-\d+|OMS-\d{8}-\d+)\b",
    re.IGNORECASE,
)
_SLOT_TRACKING_RE = re.compile(
    r"\b(YT\d{10,}|YW\d+[A-Z]*|4PX\d{8,}|TK[A-Z0-9_]{6,})\b",
    re.IGNORECASE,
)
_SLOT_SKU_RE = re.compile(
    r"\b(SKU-WH-[A-Z0-9-]+|AMZ-[A-Z0-9-]+|SHP-[A-Z0-9-]+|EB-[A-Z0-9-]+)\b",
    re.IGNORECASE,
)
_SHORT_REF_FOLLOWUP_RE = re.compile(
    r"(?:^|[，,。；;！？?!\s])(?:那)?(它|这单|该单|这个单|这个订单|这批|该SKU|这笔)(?:的|呢|吗|呀|啊|在|状态|库存|物流|轨迹|费用|明细|情况)",
    re.IGNORECASE,
)


def merge_conversation_slots(
    prev_slots: dict[str, Any] | None,
    query: str,
    bound_tenants: list[str] | None,
    role: str,
    missing_tenant_prompt_active: bool,
) -> tuple[dict[str, Any], str]:
    """合并会话级槽位记忆并在补租户或短指代追问时拼回完整查询。"""
    del role
    slots: dict[str, Any] = dict(prev_slots or {})
    slots.pop("_unauthorized_tenant", None)
    text = (query or "").strip()
    if not text:
        return slots, text
    if (
        is_full_table_scan_request(text)
        or _FOLLOWUP_RESET_RE.search(text)
        or is_pure_system_mechanism_query(text)
    ):
        return {}, text

    # 1. 继承 tenant_id 时若存在 bound_tenants 白名单必须重验，越权绝不继承
    allowed_lower = {str(t).strip().lower() for t in bound_tenants or [] if str(t or "").strip()}
    if slots.get("tenant_id") and bound_tenants:
        if str(slots["tenant_id"]).strip().lower() not in allowed_lower:
            slots.clear()

    pending = str(slots.get("pending_query") or "").strip()
    if is_full_table_scan_request(pending):
        slots.clear()
        pending = ""

    def merged(effective: str) -> tuple[dict[str, Any], str]:
        if is_full_table_scan_request(effective):
            return {}, text
        slots["pending_query"] = effective
        return slots, effective

    # 2. 提取本轮显式实体与租户
    slash = _SLASH_ORDER_RE.fullmatch(text)
    if slash:
        new_tenant, order_no = slash.groups()
        if bound_tenants and new_tenant not in allowed_lower:
            return {"_unauthorized_tenant": new_tenant}, text
        slots.clear()
        slots.update(tenant_id=new_tenant, order_no=order_no)
        return merged(f"服务商 {new_tenant} 订单号 {order_no}")

    m_order = _SLOT_ORDER_RE.search(text)
    m_track = _SLOT_TRACKING_RE.search(text)
    m_sku = _SLOT_SKU_RE.search(text)
    has_new_entity = bool(
        m_order or m_track or m_sku or _REAL_ORDER_NO_RE.search(text)
        or _BUSINESS_ENTITY_RE.search(text) or _DEMO_ENTITY_RE.search(text)
    )
    if m_order:
        slots["order_no"] = m_order.group(1)
    if m_track:
        slots["tracking_no"] = m_track.group(1)
    if m_sku:
        slots["sku"] = m_sku.group(1)

    sup_text = _extract_tenant_supplement(
        text, bound_tenants, allow_bare_digits=bool(missing_tenant_prompt_active and pending)
    )
    if text.isdigit() and not sup_text:
        return slots, text
    new_tenant: str | None = None
    if sup_text and sup_text.startswith("服务商 "):
        new_tenant = sup_text[len("服务商 "):].strip()
    elif _EXPLICIT_TENANT_RE.search(text):
        m_exp = re.search(
            r"(?:服务商|租户|supplier_?id|tenant_?id|tenant_?code)\s*[:：=（(]?\s*([A-Za-z0-9_-]+)|(TNT-[A-Za-z0-9_-]+)",
            text,
            re.IGNORECASE,
        )
        if m_exp:
            new_tenant = (m_exp.group(1) or m_exp.group(2) or "").strip() or None

    if new_tenant:
        if bound_tenants and new_tenant.lower() not in allowed_lower:
            return {"_unauthorized_tenant": new_tenant}, text
        slots["tenant_id"] = new_tenant

    # 3. 补租户或短指代追问判断
    is_tenant_sup = bool(missing_tenant_prompt_active and sup_text)
    is_short_ref = bool(
        len(text) <= 80
        and not has_new_entity
        and new_tenant is None
        and (
            _SHORT_REF_FOLLOWUP_RE.search(text)
            or is_followup_live_query(text)
        )
    )

    if is_tenant_sup:
        effective = f"{pending}（补充：{sup_text}）" if pending else sup_text
        if not has_new_entity and slots.get("order_no") and str(slots["order_no"]) not in effective:
            effective = f"{effective} {slots['order_no']}".strip()
        return merged(effective)

    if is_short_ref and (slots.get("order_no") or slots.get("sku") or slots.get("tracking_no") or slots.get("tenant_id")):
        parts: list[str] = []
        if slots.get("tenant_id") and str(slots["tenant_id"]) not in text:
            parts.append(f"服务商 {slots['tenant_id']}")
        for key in ("order_no", "tracking_no", "sku"):
            val = slots.get(key)
            if val and str(val) not in text:
                parts.append(str(val))
        parts.append(text)
        return merged(" ".join(parts).strip())

    # 4. 切到公用/规则话题时清空 pending_query；否则新实体或 ops 查询更新 pending_query
    if detect_route_intent(text) == "rule_only" and not is_tenant_sup and not is_short_ref:
        slots.pop("pending_query", None)
    elif has_new_entity or detect_route_intent(text) == "ops_diagnose":
        slots["pending_query"] = text

    return slots, text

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

_CODE_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+\.(?:java|py|xml|ts|tsx)\b"
)
_TB_NAME_RE = re.compile(r"\btb_[a-z0-9_]+\b", re.IGNORECASE)
_ERROR_CODE_RE = re.compile(
    r"\b(?:G[1-8]_[A-Z0-9_]+|LLM_TIMEOUT|AGENT_EXECUTION_ERROR|REQUEST_TIMEOUT|TENANT_ACCESS_DENIED)\b"
)
_BIZ_DATA_PAREN_RE = re.compile(
    r"[（(]\s*业务数据(?:\s*[=:：]\s*[A-Za-z0-9_-]+|\s+有值)(?:\s*[、,，]\s*业务数据(?:\s*[=:：]\s*[A-Za-z0-9_-]+|\s+有值))*\s*[)）]"
)
_OPERATOR_ESCALATION_RE = re.compile(r"(?:或转研发排查|或转技术排查|转研发排查|转技术排查)(?!单)")

SUPPORT_ALLOWED_CODE_TOOLS = frozenset(
    {
        "query_call_graph",
        "trace_table_code_lineage",
        "trace_cross_repo_flow",
        "search_code_symbol",
    }
)
SOURCE_BODY_CODE_TOOLS = frozenset(
    {
        "read_code_slice",
        "locate_symbol_definition",
    }
)
_SUPPORT_STRIPPED_CODE_KEYS = frozenset(
    {
        "code",
        "source",
        "source_code",
        "snippet",
        "content",
        "body",
        "lines",
        "line_text",
        "raw_code",
        "method_body",
    }
)
_SUPPORT_CODE_MASK = "[源码片段已屏蔽，请转研发在代码仓查阅]"
_SUPPORT_SOURCE_IMPL_RE = re.compile(
    r"^\s*(?:"
    r"(?:public|private|protected)\s+(?:static\s+|final\s+|synchronized\s+)*[\w<>?\[\],.\s]+\([^)]*\)\s*\{?"
    r"|@(?:RequestMapping|PostMapping|GetMapping|PutMapping|DeleteMapping|Service|Component|Override|Transactional|DS)\b"
    r"|(?:if|else\s+if|for|while|switch|try|catch)\s*\([^)]*\)\s*\{"
    r"|return\s+[^;]+;\s*$"
    r"|(?:this\.|[A-Za-z_]\w*\.)[A-Za-z_]\w*\([^)]*\);\s*$"
    r")"
)


def project_code_result_for_support(result: Any) -> Any:
    """对客服调用的 AST 代码工具返回值做安全投影，剥离任何源码正文字段，仅保留元数据与调用关系。"""
    if isinstance(result, dict):
        return {
            k: project_code_result_for_support(v)
            for k, v in result.items()
            if str(k).lower() not in _SUPPORT_STRIPPED_CODE_KEYS
        }
    if isinstance(result, list):
        return [project_code_result_for_support(item) for item in result]
    return result

def _add_path_identifier(identifiers: set[str], raw_path: Any) -> None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return
    p = raw_path.strip()
    identifiers.add(p)
    base = p.replace("\\", "/").rsplit("/", 1)[-1]
    if base:
        identifiers.add(base)

_COLUMN_IDENTIFIER_EXEMPT: frozenset[str] = frozenset(
    {"id", "no", "ok", "sku", "wms", "oms", "tms", "sop"}
)


def _hide_operator_technical_details(
    answer: str, state: AgentState, *, is_operator: bool = True
) -> str:
    """校验完整答复，防止跨多个模型输出片段的语句、代码仓代号或内部系统词提前送达客户端。"""
    if _SQL_ANSWER_RE.search(answer):
        return _OPERATOR_RETRY_ANSWER

    cleaned = answer
    for phrase, replacement in _OPERATOR_SYSTEM_PHRASES:
        cleaned = cleaned.replace(phrase, replacement)

    cleaned = _sanitize_internal_runtime_line(cleaned)
    cleaned = _CODE_PATH_RE.sub("业务规则", cleaned)
    cleaned = _TB_NAME_RE.sub("业务数据", cleaned)
    cleaned = _ERROR_CODE_RE.sub("系统处理受限", cleaned)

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
        tool_name = trace.get("tool")
        summary = trace.get("summary") or {}
        args = trace.get("args") or {}
        if tool_name in DATASOURCE_READ_TOOLS:
            identifiers.update(
                name for name in (summary.get("datasource_name"),) if isinstance(name, str) and name
            )
            identifiers.update(
                name for name in (summary.get("tables") or []) if isinstance(name, str) and name
            )
            for column in summary.get("columns") or []:
                if isinstance(column, str) and column:
                    if column.strip().lower() not in _COLUMN_IDENTIFIER_EXEMPT:
                        identifiers.add(column)
                elif isinstance(column, dict):
                    t_name = column.get("table_name")
                    c_name = column.get("column_name")
                    if isinstance(t_name, str) and t_name:
                        identifiers.add(t_name)
                    if (
                        isinstance(c_name, str)
                        and c_name
                        and c_name.strip().lower() not in _COLUMN_IDENTIFIER_EXEMPT
                    ):
                        identifiers.add(c_name)
            sql = args.get("sql")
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
        elif tool_name in CODE_READ_TOOLS:
            for container in (args, summary):
                if not isinstance(container, dict):
                    continue
                for key in ("repo", "repo_name", "symbol", "class_name", "method_name"):
                    val = container.get(key)
                    if isinstance(val, str) and val.strip():
                        identifiers.add(val.strip())
                for key in ("path", "file_path"):
                    _add_path_identifier(identifiers, container.get(key))
                for list_key in ("matches", "definitions"):
                    items = container.get(list_key)
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if isinstance(item, str) and item.strip():
                            identifiers.add(item.strip())
                        elif isinstance(item, dict):
                            for k in ("path", "file_path"):
                                _add_path_identifier(identifiers, item.get(k))
                            for k in ("symbol", "class_name", "method_name", "name"):
                                val = item.get(k)
                                if isinstance(val, str) and val.strip():
                                    identifiers.add(val.strip())
    pattern = "|".join(re.escape(name) for name in sorted(identifiers, key=len, reverse=True))
    cleaned = re.sub(
        rf"(?<![a-zA-Z0-9_$])(?:{pattern})(?![a-zA-Z0-9_$])",
        "业务数据",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = _BIZ_DATA_PAREN_RE.sub("", cleaned)
    if is_operator:
        cleaned = _OPERATOR_ESCALATION_RE.sub("联系客服跟进", cleaned)
    return cleaned

def _flush_operator_line_buffer(
    buf: str,
    state: AgentState,
    *,
    flush_all: bool = False,
    is_operator: bool = True,
) -> tuple[str, list[str]]:
    """运营视图按行切分并脱敏；命中 SQL/表名的行安全降级，返回 (剩余缓冲, 可发射片段)。"""
    emitted: list[str] = []
    while "\n" in buf:
        line, buf = buf.split("\n", 1)
        safe = _hide_operator_technical_details(line, state, is_operator=is_operator)
        emitted.append(safe + "\n")
    if flush_all and buf:
        emitted.append(_hide_operator_technical_details(buf, state, is_operator=is_operator))
        buf = ""
    return buf, emitted

_SUPPORT_HANDOFF_HEADING_RE = re.compile(r"^##\s+转研发排查单\s*$")
_ANY_H2_HEADING_RE = re.compile(r"^##\s+\S")
_CREDENTIAL_KEY = (
    r"[`\"']?(?:[A-Za-z0-9_]*?(?:password|passwd|pwd|secret|token|api_key|apikey|access_key))[`\"']?"
)
_CLOSED_DQ_VALUE = r'"(?:\\.|[^"\\\r\n])*"'
_CLOSED_SQ_VALUE = r"'(?:\\.|[^'\\\r\n])*'"
_CLOSED_BT_VALUE = r"`(?:\\.|[^`\\\r\n])*`"
_UNCLOSED_DQ_VALUE = r'"(?:\\.|[^"\\\r\n])*[^\r\n]*'
_UNCLOSED_SQ_VALUE = r"'(?:\\.|[^'\\\r\n])*[^\r\n]*"
_UNCLOSED_BT_VALUE = r"`(?:\\.|[^`\\\r\n])*[^\r\n]*"
_UNQUOTED_CREDENTIAL_VALUE = (
    r"(?:[^\s,;}\]]+|[,;}\]]+(?![\s]|$)(?!\s*[`\"']?[A-Za-z0-9_]+\s*[:：=](?!\s*(?:=|$|\s)))[^\s,;}\]]*)"
    r"(?:"
    r"[,;](?!\s*[`\"']?[A-Za-z0-9_]+\s*[:：=](?!\s*(?:=|$|\s)))[^\s,;}\]]*"
    r"|[}\]]+(?![\s,;}\]]|$)[^\s,;}\]]*"
    r")*"
)
_SENSITIVE_CREDENTIAL_RE = re.compile(
    rf"(?:{_CREDENTIAL_KEY}\s*[:：=]\s*(?:"
    rf"{_CLOSED_DQ_VALUE}|{_CLOSED_SQ_VALUE}|{_CLOSED_BT_VALUE}|"
    rf"{_UNCLOSED_DQ_VALUE}|{_UNCLOSED_SQ_VALUE}|{_UNCLOSED_BT_VALUE}|"
    rf"{_UNQUOTED_CREDENTIAL_VALUE})"
    rf"|Bearer\s+[A-Za-z0-9._+/=-]+)",
    re.IGNORECASE,
)
_INTERNAL_RUNTIME_FIELD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:_diagnose_step_limit_reached|_diagnose_early_stop|"
    r"_diagnose_soft_timeout|_diagnose_termination_reason|tool_traces|data_scope|allowed_tenants)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_DATASOURCE_STATUS_VALUE_MAP: dict[str, str] = {
    "not_run": "未执行",
    "all_failed": "全部受限/失败",
    "partial_failed": "部分失败",
    "ok": "正常",
}
_DATASOURCE_STATUS_CTX_RE = re.compile(
    r"(?P<key>[`\"'“”‘’]?(?:datasource_query_status|数据库查询状态)[`\"'“”‘’]?)"
    r"(?P<sep>\s*(?:==|=|:|：|\(|（)\s*)"
    r"(?P<open>[`\"'“”‘’]?)"
    r"(?P<val>not_run|all_failed|partial_failed|ok)"
    r"(?P<close>[`\"'“”‘’]?)"
    r"(?P<end>\s*(?:\)|）)?)",
    re.IGNORECASE,
)
_DATASOURCE_STATUS_KEY_RE = re.compile(r"`?datasource_query_status`?", re.IGNORECASE)
_INTERNAL_STEP_PARAM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"[`\"']?reached[`\"']?\s*(?:==|=|:|：)\s*[`\"']?(?:true|false)[`\"']?"
    r"|"
    r"[`\"']?max_steps[`\"']?\s*(?:==|=|:|：)\s*[`\"']?\d+[`\"']?"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_TECH_SAFE_BREAK_CHARS = frozenset("。！？；，、.!?;,")
_RUNTIME_LABELS = {
    "step_limit": "步数上限",
    "early_stop": "提前收口",
    "soft_timeout": "超时收口",
    "G2_SELECT_STAR": "查询列需明确指定",
    "G2_LIMIT_EXCEEDED": "查询条数超限",
    "G2_LEADING_WILDCARD": "禁止前导通配符查询",
    "G3_EXPLAIN_FAILED": "执行计划校验未通过",
    "G4_TEMPLATE_TABLE_FORBIDDEN": "禁止直接查询分表母表",
    "G4_SHARD_TABLE_NOT_FOUND": "目标分表不存在",
    "G5_QUERY_FAILED": "数据库查询未成功",
    "G5_QUERY_TIMEOUT": "查询超时已安全终止",
    "G7_SCOPE_DENIED": "数据访问权限受限",
}
_RUNTIME_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:step_limit|early_stop|soft_timeout|G[1-8]_[A-Z0-9_]+)(?![A-Za-z0-9_])"
)
_AUDIT_ID = (
    r"(?<![A-Za-z0-9_])[`\"']?audit_log_id[`\"']?[ \t]*[:：=]?[ \t]*[`\"']?\d+[`\"']?"
)
_AUDIT_ID_RE = re.compile(rf"[（(][ \t]*{_AUDIT_ID}[ \t]*[)）]|{_AUDIT_ID}", re.IGNORECASE)
_ROW_STATS_RE = re.compile(
    r"(?<![A-Za-z0-9_])[`\"']?(estimated_rows|returned_rows)[`\"']?"
    r"[ \t]*[:：=][ \t]*[`\"']?\d+[`\"']?",
    re.IGNORECASE,
)
_INTERNAL_TOOL_LABELS: dict[str, str] = {
    "query_call_graph": "调用链分析",
    "search_code_symbol": "代码符号检索",
    "read_code_slice": "源码片段读取",
    "trace_cross_repo_flow": "跨仓链路追踪",
    "locate_symbol_definition": "符号定义定位",
    "trace_table_code_lineage": "表与代码血缘追踪",
    "safe_readonly_query": "只读数据查询",
    "inspect_datasource_schema": "数据结构核查",
    "get_order_detail": "订单详情查询",
    "get_inventory_ledger": "库存台账查询",
    "get_billing_diff": "账单差异核对",
    "get_logistics_tracking": "物流轨迹查询",
    "list_related_tickets": "关联工单查询",
    "get_operation_logs": "操作日志查询",
    "create_compensation_ticket": "工单创建操作",
}
_INTERNAL_TOOL_NAME_RE = re.compile(
    r"`?(?:[A-Za-z0-9_]+\.)?(?P<tool>"
    + "|".join(re.escape(k) for k in sorted(_INTERNAL_TOOL_LABELS, key=len, reverse=True))
    + r")`?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _replace_datasource_status_ctx(match: re.Match[str]) -> str:
    val = _DATASOURCE_STATUS_VALUE_MAP.get(match.group("val").lower(), match.group("val"))
    return (
        f"数据库查询状态{match.group('sep')}"
        f"{match.group('open')}{val}{match.group('close')}{match.group('end')}"
    )


def _sanitize_internal_runtime_line(line: str) -> str:
    """对单行非围栏正文执行内部运行态字段与状态值脱敏。"""
    cleaned = _DATASOURCE_STATUS_CTX_RE.sub(_replace_datasource_status_ctx, line)
    cleaned = _DATASOURCE_STATUS_KEY_RE.sub("数据库查询状态", cleaned)
    cleaned = _sanitize_fenced_fields(cleaned)
    cleaned = _INTERNAL_STEP_PARAM_RE.sub("排查状态", cleaned)
    return _INTERNAL_TOOL_NAME_RE.sub(
        lambda m: _INTERNAL_TOOL_LABELS.get(m.group("tool").lower(), "内部工具"),
        cleaned,
    )


def _sanitize_fenced_fields(text: str) -> str:
    cleaned = _INTERNAL_RUNTIME_FIELD_RE.sub("内部状态", text)
    cleaned = _RUNTIME_VALUE_RE.sub(
        lambda m: _RUNTIME_LABELS.get(m.group(), "安全护栏已拦截"), cleaned
    )
    cleaned = _ROW_STATS_RE.sub(
        lambda m: "预估行数" if m[1].lower() == "estimated_rows" else "实际返回行数", cleaned
    )
    return _AUDIT_ID_RE.sub("", cleaned)


def _sanitize_internal_runtime_leak(text: str) -> str:
    """整段文本脱敏，围栏内保留代码语义并清洗内部运行信息。"""
    if not text:
        return text
    in_fence = False
    out: list[str] = []
    for raw_line in text.splitlines(keepends=True):
        ending = "\n" if raw_line.endswith("\n") else ""
        body = raw_line[:-1] if ending else raw_line
        if body.strip().startswith("```"):
            in_fence = not in_fence
            out.append(_sanitize_fenced_fields(raw_line))
            continue
        safe_body = _sanitize_fenced_fields(body) if in_fence else _sanitize_internal_runtime_line(body)
        out.append(safe_body + ending)
    return "".join(out)


def _split_runtime_buffer(buf: str) -> tuple[str, str]:
    """只在安全标点后提前发出正文，保留末尾至少 64 字符。"""
    if len(buf) > 120 and not (buf.count("`") % 2 or buf.lstrip().startswith("`")):
        search_end = len(buf) - 64
        for idx in range(search_end - 1, -1, -1):
            if buf[idx] in _TECH_SAFE_BREAK_CHARS:
                return buf[:idx + 1], buf[idx + 1:]
    return "", buf


def _flush_tech_line_buffer(
    buf: str,
    *,
    in_fence: bool = False,
    flush_all: bool = False,
) -> tuple[str, list[str], bool]:
    """研发视图流式行级缓冲器，返回 (remaining_buf, emitted_pieces, in_fence)。"""
    emitted: list[str] = []
    while "\n" in buf:
        line, buf = buf.split("\n", 1)
        if line.strip().startswith("```"):
            in_fence = not in_fence
            emitted.append(_sanitize_fenced_fields(line) + "\n")
            continue
        safe_line = _sanitize_fenced_fields(line) if in_fence else _sanitize_internal_runtime_line(line)
        emitted.append(safe_line + "\n")

    if not in_fence and not flush_all:
        head, buf = _split_runtime_buffer(buf)
        if head:
            emitted.append(_sanitize_internal_runtime_line(head))

    if flush_all and buf:
        if buf.strip().startswith("```"):
            in_fence = not in_fence
            emitted.append(_sanitize_fenced_fields(buf))
        else:
            emitted.append(_sanitize_fenced_fields(buf) if in_fence else _sanitize_internal_runtime_line(buf))
        buf = ""

    return buf, emitted, in_fence


def _sanitize_support_handoff_line(line: str) -> str:
    """研发单段落内仍强制屏蔽原始 SQL 代码块、敏感凭证模式与内部运行字段。"""
    if _SQL_ANSWER_RE.search(line):
        return "[SQL 已脱敏]"
    cleaned = _SENSITIVE_CREDENTIAL_RE.sub("[凭证已脱敏]", line)
    return _sanitize_internal_runtime_line(cleaned)

def _step_support_line(
    line: str,
    state: AgentState,
    in_handoff: bool,
    in_fence: bool,
) -> tuple[str, bool, bool]:
    stripped = line.strip()
    if stripped.startswith("```"):
        in_fence = not in_fence
        return _SUPPORT_CODE_MASK, in_handoff, in_fence
    if in_fence or _SUPPORT_SOURCE_IMPL_RE.match(line):
        return _SUPPORT_CODE_MASK, in_handoff, in_fence
    if _SUPPORT_HANDOFF_HEADING_RE.match(stripped) and not line.lstrip().startswith(">"):
        in_handoff = True
    elif _ANY_H2_HEADING_RE.match(stripped):
        in_handoff = False
    safe = (
        _sanitize_support_handoff_line(line)
        if in_handoff
        else _hide_operator_technical_details(line, state, is_operator=False)
    )
    return safe, in_handoff, in_fence

def _sanitize_support_answer_sections(
    answer: str, state: AgentState, *, allow_handoff: bool
) -> str:
    """客服分段脱敏：allow_handoff=False 时全文脱敏；为 True 时仅转研发排查单段落保留技术细节；全段均屏蔽源码片段。"""
    in_handoff = False
    in_fence = False
    out: list[str] = []
    for line in answer.splitlines(keepends=True):
        ending = "\n" if line.endswith("\n") else ""
        body = line[:-1] if ending else line
        if allow_handoff:
            safe, in_handoff, in_fence = _step_support_line(body, state, in_handoff, in_fence)
        else:
            stripped = body.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                safe = _SUPPORT_CODE_MASK
            elif in_fence or _SUPPORT_SOURCE_IMPL_RE.match(body):
                safe = _SUPPORT_CODE_MASK
            else:
                safe = _hide_operator_technical_details(body, state, is_operator=False)
        out.append(safe + ending)
    return "".join(out)

def _flush_support_line_buffer(
    buf: str,
    state: AgentState,
    *,
    allow_handoff: bool,
    in_handoff: bool = False,
    in_fence: bool = False,
    flush_all: bool = False,
) -> tuple[str, list[str], bool, bool]:
    """客服流式脱敏，标题、围栏、SQL 和凭证按完整行处理，严禁源码片段透出。"""
    if not allow_handoff:
        in_handoff = False

    def clean(line: str) -> str:
        nonlocal in_handoff, in_fence
        if allow_handoff:
            safe, in_handoff, in_fence = _step_support_line(line, state, in_handoff, in_fence)
            return safe
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            return _SUPPORT_CODE_MASK
        if in_fence or _SUPPORT_SOURCE_IMPL_RE.match(line):
            return _SUPPORT_CODE_MASK
        return _hide_operator_technical_details(line, state, is_operator=False)

    emitted: list[str] = []
    while "\n" in buf:
        line, buf = buf.split("\n", 1)
        emitted.append(clean(line) + "\n")
    if flush_all and buf:
        emitted.append(clean(buf))
        buf = ""
    elif not in_fence and len(buf) > 120 and not buf.lstrip().startswith("#"):
        head, tail = _split_runtime_buffer(buf)
        if (
            head and head[-1] != "." and not tail.lstrip().startswith(("#", "```"))
            and not re.search(r"\bSELECT\b", head, re.IGNORECASE)
            and not _SQL_ANSWER_RE.search(head)
            and not _SENSITIVE_CREDENTIAL_RE.search(head)
        ):
            emitted.append(clean(head))
            buf = tail
    return buf, emitted, in_handoff, in_fence

