# WMS-Copilot

[![CI/CD](https://github.com/xiaohai1222/WMS-Copilot/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/xiaohai1222/WMS-Copilot/actions/workflows/ci-cd.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)
![Next.js 16](https://img.shields.io/badge/Next.js-16-000000)
![PostgreSQL pgvector](https://img.shields.io/badge/PostgreSQL_16-pgvector-4169E1)
![Docker Compose](https://img.shields.io/badge/Docker-6_Services-2496ED)

面向跨境电商云仓（OMS / WMS / TMS）的 AI 智能运维工作台。针对订单入库卡审、SKU 映射缺失、包材与 MES 加工费对账、仓位库存快照核销、物流超期赔付及历史归档单回溯，提供「实时查数 → 规则溯源 → 人工审批建单」的完整闭环。

**在线演示**（脱敏模拟数据）：
- 运维工作台：http://166.88.98.65 （右上角切换「直连网关」体验实时排查与审批）
- 评测看板：http://166.88.98.65/evals

---

## 系统架构

```mermaid
flowchart LR
    U["云仓运营 / 客服"] --> N["Nginx (:80)\n同源反代 / SSE 无缓冲"]
    N -- "/" --> W["Next.js 16 工作台\n(:3001)"]
    N -- "/api/" --> A["FastAPI + LangGraph\n(:8100)"]
    A -- "MCP Streamable HTTP" --> M["FastMCP 业务工具\n(:8101)"]
    A -- "Hybrid RAG + Checkpointer" --> P[("PostgreSQL 16\n+ pgvector")]
    M --> P
    A -. "Trace / Cost" .-> L["Langfuse (:3100)"]
```

---

## 核心能力与工程亮点

- **有状态编排与人工审批（HITL）**：基于 LangGraph 7 节点状态机 + PostgreSQL Checkpointer 实现会话持久化与断点恢复；涉及赔付/调账等写操作时通过 `interrupt()` 挂起，经运营人工核对金额后由网关校验身份与幂等键落库。
- **MCP 业务工具读写隔离**：独立 FastMCP 服务暴露订单、账单、库存快照、物流轨迹、操作日志与归档回溯等 6 个只读工具 + 1 个受控写工具；排障阶段硬隔离只读白名单，模型无法触达写接口。
- **Hybrid RAG 原文溯源**：Markdown 父子分块 + 业务编码保留分词，`pgvector` 向量与 BM25 并行召回 → RRF 融合 → Rerank 重排，正文 `[1][2]` 角标联动右侧规则原文高亮。
- **全链路观测与性能调优**：接入 Langfuse v2 记录完整嵌套 Span、Token 与费用，配套全链路超时降级与脱敏 JSON 日志；通过本机回环禁代理连接池、多工具并发与 RAG Singleflight 后台预热，核心链路耗时显著压降。
- **40 题量化评测与自动发布**：内置 5 并发 A/B 评测流水线并接入 `/evals` 实时看板；6 容器 Docker Compose 一键编排 + GitHub Actions 自动质检与 VPS 滚动发布。

### 实测数据

| 维度 | 基线 | 优化 / 混合重排后 | 变化 |
| :--- | :---: | :---: | :---: |
| 本地 MCP 单次调用耗时 | 1500–4600 ms | **40–64 ms** | **-97%** |
| 首字延迟（`first_token`） | 10.11 s | **6.65 s（冷）/ 2.42 s（热）** | **-34% ~ -76%** |
| 端到端总耗时（同单排查） | 15.12 s | **10.59 s（冷）/ 6.60 s（热）** | **-30% ~ -56%** |
| 40 题工具调用准确率 | 100%（40/40） | **100%（40/40）** | 0 误调写工具 |
| 40 题 Judge 均分（`vector_only` → `hybrid_rerank`） | 92.50% | **93.75%**（场景题 `87.5% → 89.6%`） | **+1.35%** |

---

## 配套研发工具

仓库内置两套与业务代码解耦的本地效率工具（随 Git 跨电脑同步，仅本机运行不暴露公网）：

### 1. 多智能体调度平台（`.agent-hub/` · 本地 `:8200`）
支持 Antigravity、Cursor、Codex、Claude 等多 CLI 动态协同：
- **动态路由与目录锁**：自动探测本机可用 CLI，按角色（`backend` / `frontend` / `reviewer`）隔离可写目录防止冲突，缺失工具自动降级兜底；
- **跨电脑交接与可视化看板**：支持 `HANDOFF.md` 一键交接快照与 Web 调度台（`http://127.0.0.1:8200`）。

```powershell
python .agent-hub/bin/hub.py plan --host antigravity     # 查看本机实时路由
python .agent-hub/bin/ui_server.py --port 8200           # 启动 Web 调度看板
```

### 2. 本地一键启停控制台（`dev-control/` · 本地 `:17332`）
单页静默托管全部 6 个本地开发服务（PostgreSQL、Langfuse、MCP、Agent、Web、Agent Hub）：
- 无黑框一键启停/重启、实时端口探活、日志自动脱敏；支持生成桌面快捷方式。

```powershell
node dev-control/server.cjs                              # 启动控制台 http://127.0.0.1:17332
powershell -ExecutionPolicy Bypass -File dev-control/install-shortcut.ps1  # 创建桌面图标
```

---

## 快速启动

### 生产环境（Docker 6 容器一键启动）

```bash
cp .env.example .env                                     # 填入 LLM / Embedding / Rerank Key
docker compose --env-file .env -f infra/docker-compose.prod.yml up -d --build
docker compose --env-file .env -f infra/docker-compose.prod.yml exec agent wms-ingest
```

启动后直接访问 `http://127.0.0.1`（工作台）、`http://127.0.0.1/evals`（评测看板）、`http://127.0.0.1:3100`（Langfuse）。

### 本地开发与评测

```powershell
node dev-control/server.cjs                              # 一键拉起本地全栈服务
apps\agent\.venv\Scripts\pytest.exe apps\agent\tests -v  # 运行后端 17 项测试
apps\agent\.venv\Scripts\python.exe -B evals/run_ab.py --concurrency 5  # 跑 40 题 A/B 评测
```

---

## 目录概览

```text
├── apps/
│   ├── mcp-server/      # FastMCP 独立业务工具服务 + Dockerfile
│   ├── agent/           # FastAPI SSE 网关 + LangGraph + Hybrid RAG + Dockerfile
│   └── web/             # Next.js 16 前端工作台（standalone 多阶段构建）
├── infra/               # 生产 6 容器 Compose、Nginx SSE 反代与初始化 SQL
├── data/                # 脱敏云仓规则文档（kb_docs/）与 40 题黄金评测集
├── evals/               # 5 并发评测脚本、A/B 汇总工具与实测报表
├── .agent-hub/          # 去中心化多智能体调度中心（:8200）
├── dev-control/         # 本地全栈一键启停控制台（:17332）
└── .github/workflows/   # GitHub Actions CI 质检 + VPS 自动滚动部署
```

- 架构与 SSE 协议：[docs/architecture.md](docs/architecture.md)
- 40 题 A/B 详细报告：[docs/review_eval_ab.md](docs/review_eval_ab.md)
