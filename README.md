# WMS-Copilot —— 跨境云仓智能运维 Copilot

面向跨境电商云仓（OMS / WMS / TMS）真实业务场景的 **Production-Ready AI Agent 全栈项目**，覆盖多渠道订单入库异常排查、店铺/仓内 SKU 映射核查、包材与 MES 加工费资损审计、仓位快照偏差诊断、物流超期赔付判定、半年归档库回溯与人工审批工单闭环。

## 核心技术栈（前后端分离）

- **AI 编排后端 (`apps/agent`)**：Python + FastAPI + LangGraph (`StateGraph` / `AsyncPostgresSaver` / `interrupt()` HITL) + DeepSeek
- **标准工具服务 (`apps/mcp-server`)**：Python + FastMCP（独立 MCP Server，暴露业务只读查询与受控写操作工具）
- **企业级 RAG**：PostgreSQL (`pgvector`) + 全文检索（BM25 / TSVector）+ RRF 融合 + Reranker 重排 + 原文引用溯源
- **前端交互工作台 (`apps/web`)**：Next.js (App Router) + TypeScript + Tailwind CSS + shadcn/ui + SSE 流式 Agentic UI
- **可观测与评测 (`evals/`)**：Langfuse 全链路 Trace + Ragas / LLM-as-a-Judge 自动化评测对比

## 目录结构

```text
WMS-Copilot/
├── docs/              # 系统架构设计、协议定义与面试题库
├── infra/             # Docker Compose (PG+pgvector, Langfuse) 与初始化 SQL
├── data/              # 模拟 SOP/赔付规则文档与黄金评测集
├── apps/
│   ├── mcp-server/    # FastMCP 跨境云仓业务工具服务
│   ├── agent/         # FastAPI + LangGraph + Hybrid RAG 编排服务
│   └── web/           # Next.js Agentic UI 工作台
└── evals/             # Ragas 自动化评测流水线与对比报告
```

## 快速启动基础设施（Phase 0）

1. 复制环境变量模板：
   ```powershell
   Copy-Item .env.example .env
   ```
2. 启动 PostgreSQL (`pgvector`) 与 Langfuse：
   ```powershell
   docker compose -f infra/docker-compose.yml --env-file .env up -d
   ```
3. 访问 Langfuse 后台：`http://localhost:3100`

> 详细架构与 SSE 事件协议见 [docs/architecture.md](./docs/architecture.md)。
