# WMS-Copilot — 跨境云仓智能运维 Copilot

[![CI/CD Pipeline](https://github.com/xiaohai1222/WMS-Copilot/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/xiaohai1222/WMS-Copilot/actions/workflows/ci-cd.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Next.js 16](https://img.shields.io/badge/Next.js-16_App_Router-000000?logo=nextdotjs&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-HITL_%2B_PG_Checkpointer-1f3a3d)
![FastMCP](https://img.shields.io/badge/MCP-FastMCP_Streamable_HTTP-0f766e)
![PostgreSQL pgvector](https://img.shields.io/badge/PostgreSQL_16-pgvector-4169E1?logo=postgresql&logoColor=white)
![Docker Compose](https://img.shields.io/badge/Docker-6_Services_Prod_Stack-2496ED?logo=docker&logoColor=white)

面向跨境电商云仓（OMS / WMS / TMS）真实业务场景的 **Production-Ready AI Native 全栈智能运维系统**。覆盖多渠道订单入库卡审排查、店铺/仓内 SKU 映射核查、包材费与 MES 加工费资损对账、仓位库存快照审计、物流超期赔付判定、半年历史归档单回溯与 **Human-in-the-Loop（HITL）人工审批落库闭环**。

本项目不仅交付了完整的生产级 AI 全栈应用与 40 题黄金评测体系，还自研了仓内解耦的 **去中心化多智能体协同调度中心（`.agent-hub`）** 与 **本地全栈静默一键运维控制台（`dev-control`）**，实现从开发协作、联机评测到 Docker + GitHub Actions CI/CD 自动发布的端到端工程闭环。

> **在线体验（脱敏模拟数据，直连公网 6 容器环境）**
> - 智能运维工作台：http://166.88.98.65
> - 40 题 A/B 实时评测看板：http://166.88.98.65/evals
> - 推荐体验话术（右上角切至「直连网关」）：
>   1. `排查订单 CB202611200002 的账单差异，并帮我发起净差额调账工单`（体验费用表 + 原文高亮 + HITL ¥1.50 人工审批落库）
>   2. `只核对订单 CB202611200002 的包材费与贴标费差异，不建单`（体验只读拦截，不误触审批）
>   3. `帮我查一下半年以上的老订单 CB202603100088 为什么常规列表看不到`（体验自动下钻归档库回溯）
>   4. `云途物流超期未上网的赔付标准和上限是多少？`（体验纯规则 Hybrid RAG + `[1][2]` 原文溯源）

---

## 一、系统总体架构（生产级 6 容器编排）

```mermaid
flowchart TB
    User["云仓运营 / 客服 / 面试官"] --> Nginx["Nginx 80 统一反向代理\n/ -> Web | /api/ -> Agent (SSE 无缓冲)"]

    Nginx -- "/" --> Web["apps/web\nNext.js 16 (standalone) + TS + Tailwind v4\nSSE 流式对话 / 财务表 / 原文高亮 / HITL 审批 / 评测看板"]
    Nginx -- "/api/ (SSE)" --> AgentAPI["apps/agent\nFastAPI 流式网关 + LangGraph 7 节点状态机"]

    subgraph AgentCore["AI 编排与检索核心 (Python 3.12)"]
        AgentAPI --> Graph["LangGraph StateGraph\nRouter -> Diagnose -> Hybrid RAG -> Proposal -> HITL interrupt() -> Execute -> Synthesize"]
        Graph --> RAG["Hybrid RAG + Rerank\nMarkdown 父子分块 + pgvector + BM25 + RRF + Reranker + Singleflight 预热"]
        Graph --> Checkpointer["PostgreSQL Checkpointer\n会话持久化 / 进程重启断点恢复"]
    end

    Graph -- "MCP Protocol (Streamable HTTP, 40-64ms)" --> MCP["apps/mcp-server\nFastMCP 独立业务工具服务\n6 只读工具 / 1 异步补拉 / 1 高危写工具硬隔离"]

    MCP --> PG[("PostgreSQL 16 + pgvector\n业务库 + 归档库 + 向量知识库 + Checkpointer")]
    RAG --> PG
    Checkpointer --> PG

    Graph -. "Langfuse v2 CallbackHandler" .-> Langfuse["Langfuse 可观测后台 (:3100)\n8 层嵌套 Span / Token / 费用估算"]
    Evals["evals/ (5 并发 A/B 评测流水线)"] --> AgentAPI
```

### LangGraph 7 节点与 HITL 人工审批流转

```mermaid
stateDiagram-v2
    [*] --> router_node
    router_node --> rag_node : 纯规则/SOP 咨询（0 误调工具）
    router_node --> diagnose_agent_node : 订单/账单/库存/物流/日志只读排障

    diagnose_agent_node --> rag_node : 并发调用只读 MCP + 后台预热 RAG
    rag_node --> action_proposal_node : 核对规则条款与异常事实
    action_proposal_node --> human_approval_node : 明确写诉求 -> interrupt() 挂起持久化
    action_proposal_node --> synthesize_node : 只读查询/无异常 -> 直接汇总

    human_approval_node --> execute_action_node : 人工批准/修改参数 (approve / edit)
    human_approval_node --> synthesize_node : 人工驳回 (reject)
    execute_action_node --> synthesize_node
    synthesize_node --> [*]
```

---

## 二、核心技术亮点与实测数据

### 1. 生产级安全与状态机治理
- **MCP 工具读写物理隔离**：排障节点在动态拉取 Schema 时硬过滤仅挂载 6 个只读工具（含按需全链路操作日志 `get_operation_logs`），模型在排障阶段完全看不到写工具；
- **HITL 网关可信鉴权 + 防篡改**：人工审批卡片提交至 `/api/chat/resume` 时，网关强制忽略客户端伪造的 `approved_by`、校验租户白名单与挂起提案一致性，通过 `idempotency_key` + PostgreSQL 部分唯一索引杜绝并发重复建单；
- **全链路生产防护**：支持请求级超时保护（标准 `REQUEST_TIMEOUT` SSE 事件）、上游 LLM 异常自动切换为**结构化事实降级输出**、全链路脱敏 JSON 结构化日志与 Langfuse v2 嵌套 Span / 费用实时追踪。

### 2. 数据驱动的性能工程实测（同单 `CB202611200002`）

通过结构化日志毫秒级拆解，先后落地「关闭默认隐藏思考 Token + 诊断节点 `DONE` 极简退出 + 本机回环 `trust_env=False` 连接池 + 多 MCP 工具 `asyncio.gather` 并发 + `pgvector/BM25` 并行召回 + `prefetch` Singleflight 预热 + 120s TTL/LRU 缓存」，取得显著实测收益：

| 优化指标 | 优化前基线 | 优化后（冷缓存） | 优化后（热缓存） | 提升幅度 |
| :--- | :---: | :---: | :---: | :---: |
| **本地 MCP 单次耗时** | 1500–4600 ms | **40 ms** | **64 ms** | **-97%** |
| **`rag_node` 阻塞耗时** | ~4.80 s | **0.34 s**（并发预热隐藏） | **0.00 s**（命中缓存） | **-93% ~ -100%** |
| **首字延迟（`first_token`）** | 10.11 s | **6.65 s** | **2.42 s** | **-34% ~ -76%** |
| **端到端总耗时（`total`）** | 15.12 s | **10.59 s** | **6.60 s** | **-30% ~ -56%** |
| **80 轮全量 A/B 评测总耗时** | ~44 分钟（串行） | **~6 分钟（5 并发）** | — | **提速 7.3x** |

### 3. 40 题黄金评测集真实 A/B 对比（`evals/reports/ab_summary.json`）

评测集 `data/eval_dataset.jsonl` 涵盖 24 道 6 大场景排障题、8 道纯规则题、4 道组合查询题与 4 道防幻觉边界题，5 并发实跑 40×2 轮（**0 评分报错、0 误触发写工具**）：

| 评测指标 | 实验 A：`vector_only` | 实验 B：`hybrid_rerank` | B 相对改善 |
| :--- | :---: | :---: | :---: |
| **Tool Call Accuracy** | 100.0%（40/40） | **100.0%（40/40）** | 持平（满分） |
| **LLM-as-a-Judge 总均分** | 92.50%（40） | **93.75%（40）** | **+1.35%** |
| └ 复杂场景排障（24 题） | 87.50% | **89.58%** | **+2.38%** |
| └ 纯规则 / 组合 / 防幻觉（16 题） | 100.0% | **100.0%** | 持平（满分） |
| **P95 完成延迟** | 32.7 s | 34.2 s | +1.5 s（Rerank 代价） |
| **平均 Token 用量** | 7,447 | 7,646 | +2.67%（单题约 \$0.0005） |

> 完整实验分析见 [docs/review_eval_ab.md](docs/review_eval_ab.md)；前端 `/evals` 看板实时读取该报表展示。

---

## 三、自研研发提效双引擎（工程亮点）

除业务系统外，本仓库沉淀了两套完全与业务代码解耦的**本地研发基础设施工具**（出于安全红线仅用于本机研发，刻意不暴露至公网生产容器）：

### 1. 去中心化多智能体协同调度中心（`.agent-hub/`，本地端口 `8200`）
面向多 AI CLI（Antigravity / Cursor CLI / OpenAI Codex / Claude Code）协作开发的插件化调度系统，解决多 Agent 协作时的**冲突覆盖、厂商锁定与跨电脑断档**三大痛点：
- **纯指挥官模式（Pure Commander）**：当前与人对话的任意 AI 自动担任总控，仅负责方案对齐、派单、验收与唯一回写进度大纲；业务编码分别派发给子 Agent 或在线外部 CLI Worker；
- **动态探测 + 自动降级路由**：通过 `.agent-hub/registry.json` 与 `routing.json` 自动探测本机在线 CLI，按 `prefer` 优先级分配角色，缺失工具自动降级由总控子 Agent 兜底；
- **按角色目录边界锁（防撞车）**：
  - `[backend]`：`apps/agent/**`、`apps/mcp-server/**`、`data/kb_docs/**`、`infra/**`
  - `[frontend]`：`apps/web/**`
  - `[reviewer]`：`evals/**`、`data/eval_dataset.jsonl`、`docs/review_*.md`
- **跨电脑无缝交接 + Web 可视化看板**：内置 `HANDOFF.md` 快照交接机制与可视化 Web 调度面板（`http://127.0.0.1:8200`），支持单机 `local.override.json` 覆盖且不污染 Git。

```powershell
# 1. 探测本机在线 AI 员工与当前角色分工路由
python .agent-hub/bin/hub.py plan --host antigravity

# 2. 按角色自动派单（内置 Windows .cmd 多行参数防截断与 stdin 隔离）
python .agent-hub/bin/hub.py dispatch --role frontend --host antigravity --prompt-file task.md

# 3. 启动可视化多智能体调度看板（http://127.0.0.1:8200）
python .agent-hub/bin/ui_server.py --port 8200

# 4. 换电脑下班交接快照
python .agent-hub/bin/hub.py handoff --note "完成阶段验收与部署"
```

### 2. 本地全栈静默一键启停控制台（`dev-control/`，本地端口 `17332`）
无需记忆 6 个终端命令，通过轻量 Node.js 控制台统一静默托管本地开发全栈服务（**PostgreSQL 5435 / Langfuse 3100 / MCP 8101 / Agent 8100 / Web 3001 / Agent Hub 8200**）：
- **静默无黑框运行**：一键启动/停止/重启任意单个或全部服务，自动检测端口占用与服务探活；
- **实时脱敏日志查看**：Web 面板内直接查看各服务日志，自动对 API Key / 密码 / Token 进行正则脱敏隐藏；
- **支持生成桌面快捷方式**：双击即可呼起整套开发环境。

```powershell
# 方式 A：直接启动控制台（自动打开 http://127.0.0.1:17332）
powershell -ExecutionPolicy Bypass -File dev-control/launch.ps1

# 方式 B：命令行启动控制台服务
node dev-control/server.cjs

# 可选：在 Windows 桌面创建一键启动图标
powershell -ExecutionPolicy Bypass -File dev-control/install-shortcut.ps1
```

---

## 四、仓库目录结构

```text
WMS-Copilot/
├── .github/workflows/ci-cd.yml   # GitHub Actions CI 质量门禁 + VPS Docker 自动滚动发布
├── .agent-hub/                   # 自研去中心化多智能体协同调度中心（本地 :8200）
├── dev-control/                  # 本地全栈 6 服务静默一键运维控制台（本地 :17332）
├── infra/
│   ├── docker-compose.yml        # 本地基础设施编排（PG pgvector + Langfuse v2）
│   ├── docker-compose.prod.yml   # 生产全栈 6 容器编排（Nginx 80 + Web + Agent + MCP + PG + Langfuse）
│   ├── nginx.conf                # 80 端口同源反向代理（SSE 无缓冲专用配置）
│   └── init_sql/                 # 脱敏云仓业务表、归档表、操作日志表、向量表与 6 大场景种子数据
├── data/
│   ├── kb_docs/                  # 6 篇脱敏云仓 SOP / 赔付 / 计费 / 排查规则文档
│   └── eval_dataset.jsonl        # 40 题黄金评测集（含边界题与防幻觉题）
├── apps/
│   ├── mcp-server/               # Python FastMCP 独立业务工具服务（:8101）+ 生产 Dockerfile
│   ├── agent/                    # FastAPI SSE 网关 + LangGraph + Hybrid RAG + Langfuse（:8100）+ Dockerfile
│   └── web/                      # Next.js 16 Agentic UI 工作台（:3001）+ 多阶段 standalone Dockerfile
├── evals/                        # 5 并发评测器、A/B 汇总工具、单测与真实评测报表（evals/reports/）
├── docs/                         # 系统架构文档、阶段大纲、A/B 评审报告与高频面试题库（21 题）
└── .env.example                  # 环境变量模板（严禁提交真实密钥）
```

---

## 五、快速启动与使用指南

### 方式 1：生产级全栈 Docker 一键部署（推荐，6 容器零依赖）

```bash
# 1. 复制环境变量模板并填入你的 LLM / Embedding / Rerank API Key
cp .env.example .env

# 2. 一键构建并拉起 6 容器（PG + Langfuse + MCP + Agent + Web + Nginx 80）
docker compose --env-file .env -f infra/docker-compose.prod.yml up -d --build

# 3. 首次启动必须执行一次知识库向量化入库（幂等，写入 6 篇 55 个父子切片）
docker compose --env-file .env -f infra/docker-compose.prod.yml exec agent wms-ingest

# 4. 确认全部 6 个容器均为 Up (healthy)
docker compose --env-file .env -f infra/docker-compose.prod.yml ps
```

启动完成后直接访问：
- **运维工作台**：`http://127.0.0.1`（或 VPS 公网 IP，无需加端口后缀）
- **评测看板**：`http://127.0.0.1/evals`
- **Langfuse 观测台**：`http://127.0.0.1:3100`

### 方式 2：本地开发环境一键启动（配合 `dev-control`）

```powershell
# 1. 启动本地一键运维控制台，在浏览器 http://127.0.0.1:17332 中点击启动全部服务
node dev-control/server.cjs

# 2. 运行后端全量自动化测试（17 项全绿）
apps\agent\.venv\Scripts\pytest.exe apps\agent\tests -v

# 3. 运行 40 题 5 并发 A/B 自动化评测
apps\agent\.venv\Scripts\python.exe -B evals/run_ab.py --concurrency 5
```

### 方式 3：GitHub Actions 全自动 CI/CD 流水线

本项目已配置 [.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml)：
1. 每次 `git push` / `PR` 自动触发 **CI Quality Gate**：执行 40 题黄金评测集校验、12 项离线单测与 Next.js `pnpm lint && pnpm build`；
2. 在 GitHub Repository Settings 中配置 Secrets（`VPS_HOST`、`VPS_USER`、`VPS_SSH_KEY`）并设置 Variable `ENABLE_VPS_DEPLOY=true` 后，CI 绿灯将自动 SSH 登录服务器执行 `git pull`、`docker compose up -d --build`、`/api/health` 探活与 `docker image prune -f` 旧镜像清理。

---

## 六、演进路线（Roadmap）

- [x] **V1.0 全栈闭环上线（已完成）**：MCP 读写隔离 + Hybrid RAG & Rerank + LangGraph HITL + Langfuse v2 观测 + 性能优化 + 40 题 A/B 评测 + 6 容器 Docker 化 + GitHub Actions CI/CD 自动发布 + 自研 `.agent-hub` 与 `dev-control`。
- [ ] **V1.1 独立运维管理后台（`/admin`）与真实业务接入**：新增面向管理员的 `/admin` 独立后台（规则知识库在线编辑与一键重索引、模型与检索策略热配置、算力费用聚合看板），以及将 MCP Server 数据源无缝切换对接自有真实业务系统（Java/Spring Boot 接口或只读从库）的适配模板。

---

更多架构设计与工程复盘文档：
- 系统架构与 SSE 协议：[docs/architecture.md](docs/architecture.md)
- 40 题 A/B 评测报告：[docs/review_eval_ab.md](docs/review_eval_ab.md)
- 工程实战与排障沉淀：[docs/interview_qa.md](docs/interview_qa.md)
