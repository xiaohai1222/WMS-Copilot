# WMS-Copilot 系统架构与协议设计

## 1. 系统定位与总体架构

**WMS-Copilot（跨境云仓智能运维 Copilot）** 采用标准前后端分离 + 独立工具服务（MCP Server）架构，覆盖跨境云仓（OMS / WMS / TMS）真实业务中的订单入库校验、SKU 映射排障、账单计费核对、仓位库存快照审计、物流超期赔付判定、半年归档库回溯与工单人工审批闭环。

```mermaid
flowchart TB
    User["运营 / 客服 / 仓库运维人员"] --> Web["apps/web\nNext.js (App Router) + TS + shadcn/ui\nSSE流式对话 / 工具卡片 / 原文高亮 / HITL审批"]

    Web -- "HTTP + SSE (/api/chat/stream, /api/chat/resume)" --> AgentAPI["apps/agent\nFastAPI 流式网关 + LangGraph StateGraph"]

    subgraph AgentCore["AI Agent 核心层 (Python)"]
        AgentAPI --> Graph["LangGraph 状态机\nRouter / Diagnose / RAG / Proposal / HITL / Execute / Synthesize"]
        Graph --> RAG["Hybrid RAG 引擎\npgvector + 全文BM25 + RRF + Reranker"]
        Graph --> Checkpointer["AsyncPostgresSaver\n线程持久化 / 断点恢复 / Time Travel"]
    end

    Graph -- "MCP Protocol (Streamable HTTP)" --> MCP["apps/mcp-server\nFastMCP 独立业务工具服务\n订单/SKU映射/账单/库存快照/物流轨迹/归档库/建工单"]

    Graph -- "OpenAI 兼容协议" --> LLM["DeepSeek (deepseek-chat)"]
    RAG -- "Embedding / Rerank" --> Embed["bge-m3 / bge-reranker"]

    MCP --> PG[("PostgreSQL 16 + pgvector\n业务库 + 归档库 + 向量库 + Checkpointer")]
    RAG --> PG
    Checkpointer --> PG

    Graph -. "CallbackHandler Trace" .-> Langfuse["Langfuse 可观测后台\nSpan追踪 / Token成本 / Eval实验"]
    Evals["evals/\nRagas + LLM-as-a-Judge 评测流水线"] -. "Experiment 上报" .-> Langfuse
    Evals --> AgentAPI
```

---

## 2. 跨境云仓核心业务模型（脱敏抽象）

### 2.1 订单多渠道入库与状态机

- **订单来源（`source_channel`）**：
  - `OMS_PUSH`：自有 OMS 创建推单
  - `ERP_SYNC`：外部 ERP 定时任务拉单
  - `OPEN_API`：客户开放 API 推单
  - `TMS_MANUAL`：TMS 后台手动创建
  - `SYSTEM_SELF`：系统自建补发/内部单
- **订单主状态机（`order_status`）**：
  - `PENDING_AUDIT`（待审核：校验租户、客户余额、物流渠道、包材匹配、店铺 SKU → 仓内 SKU 映射）
  - `PENDING_DISPATCH`（待交运：拉取物流商面单与运单号）
  - `PENDING_SHIP`（待发货）
  - `SHIPPING`（发货中，细分 `warehouse_task_status`：`ALLOCATING` 配货 → `PICKING` 分拣 → `VERIFYING` 校验 → `PACKING` 打包）
  - `COMPLETED`（已完成）
  - **归档机制**：已完成超过 6 个月的订单定时迁移至历史归档表 `orders_archive`（运维在热表查不到单时，Copilot 自动下钻查归档库）。

### 2.2 6 大典型脱敏业务演示场景

| 编号 | 订单号 / 目标 | 场景类型 | 触发能力 |
| :--- | :--- | :--- | :--- |
| 1 | `CB202611200001` | 店铺 SKU 未映射仓内 SKU 导致订单卡在待审核 | MCP 查订单 + SKU 映射诊断 + SOP 检索 |
| 2 | `CB202611200002` | 包材费重复扣费 + MES 贴标加工费漏扣（资损核对） | MCP 账单快照比对 + 计费 SOP 检索 + HITL 建调账工单 |
| 3 | `CB202611150003` | 云途物流超期 6 天未上网（触发赔付条款） | MCP 查物流轨迹 + Hybrid RAG 检索赔付条款 + 原文高亮 + HITL 建赔付工单 |
| 4 | `SKU-WH-9001` / `SZ-A01` | 历史字段截断导致仓位/进销存快照数据缺失与偏差 | MCP 查库存流水与快照偏差 + 排查手册检索 + 补数核销工单提案 |
| 5 | `CB202603100088` | 超过半年的历史订单已迁移归档库，热表查无此单 | MCP 自动回退查 `orders_archive` 归档库并说明原因 |
| 6 | `CB202611280006` | 正常已完成订单（对照组） | 验证 Agent 不产生幻觉报错、不误触发建单 |

---

## 3. LangGraph 状态机流转设计（Phase 3 实现蓝图）

```mermaid
stateDiagram-v2
    [*] --> router_node
    router_node --> rag_node : 纯规则/SOP咨询
    router_node --> diagnose_agent_node : 订单/库存/账单/轨迹排障

    diagnose_agent_node --> rag_node : 需核对计费或赔付规则
    diagnose_agent_node --> synthesize_node : 仅查询结论，无需写操作

    rag_node --> action_proposal_node : 存在明确异常且涉及建工单/调账
    rag_node --> synthesize_node : 纯咨询或无需写操作

    action_proposal_node --> human_approval_node : 触发 interrupt() 暂停等待人工确认
    human_approval_node --> execute_action_node : 人工批准 (approve / edit)
    human_approval_node --> synthesize_node : 人工驳回 (reject)

    execute_action_node --> synthesize_node
    synthesize_node --> [*]
```

### 核心设计要点（面试高频考点）

1. **状态隔离与 Reducer**：`messages` 采用 `add_messages` Reducer 追加；`citations`、`tool_traces` 使用去重合并 Reducer，避免多分支状态覆盖。
2. **Postgres Checkpointer 持久化**：以 `thread_id` 为会话维度持久化每一步节点快照，服务重启后待审批工单仍可从数据库断点恢复。
3. **Human-in-the-Loop（HITL）**：所有会修改业务状态的 MCP 写工具（如 `create_compensation_ticket`）严禁模型静默执行，必须经过 `human_approval_node` 的 `interrupt()` 挂起，等待前端用户审核金额/条款后通过 `Command(resume=...)` 放行。

---

## 4. 前后端 SSE 流式事件协议（Phase 4 / Phase 5 契约）

`POST /api/chat/stream` 与 `POST /api/chat/resume` 统一返回 `text/event-stream`，每条事件格式为：

```text
event: <event_type>
data: <json_payload>
```

| `event_type` | `data` 核心字段 | 前端展示效果 |
| :--- | :--- | :--- |
| `node_status` | `{"node": "diagnose_agent", "status": "running", "label": "正在排查订单与账单数据..."}` | 折叠式执行时间轴进度条 |
| `tool_start` | `{"call_id": "...", "tool": "get_billing_diff", "args": {"order_no": "..."}}` | 展示“工具调用中”卡片与入参 |
| `tool_end` | `{"call_id": "...", "tool": "get_billing_diff", "duration_ms": 42, "summary": {...}}` | 卡片切换为完成态，可展开 JSON |
| `citations` | `{"items": [{"index": 1, "chunk_id": "...", "doc_title": "...", "section": "...", "snippet": "..."}]}` | 绑定回答中的 `[1][2]` 可点击角标与右侧原文抽屉 |
| `token` | `{"content": "..."}` | Markdown 实时打字机流式渲染 |
| `interrupt_approval` | `{"thread_id": "...", "action_type": "create_compensation_ticket", "payload": {...}, "rule_basis": "..."}` | 弹出 HITL 人工审批交互卡片（支持修改并批准/驳回） |
| `done` | `{"thread_id": "...", "trace_id": "...", "usage": {"prompt_tokens": 0, "completion_tokens": 0}}` | 结束流式状态并显示本次耗时与 Trace ID |
| `error` | `{"code": "...", "message": "..."}` | 优雅展示错误提示与重试按钮 |

---

## 5. 本地端口规划

| 服务 | 宿主机端口 | 说明 |
| :--- | :---: | :--- |
| PostgreSQL 16 + pgvector | `5435` | 避开本机已有 5432 / 5433 端口冲突 |
| Langfuse Web UI | `3100` | 本地轻量版可观测面板（`langfuse/langfuse:2`） |
| FastAPI Agent 网关 | `8100` | 对前端提供 REST + SSE 接口（避开 8000 冲突） |
| FastMCP 业务工具服务端 | `8101` | 独立进程 MCP Server（Streamable HTTP） |
| Next.js 前端工作台 | `3001` | Agentic UI 演示前端 |
