# WMS-Copilot

[![CI/CD](https://github.com/xiaohai1222/WMS-Copilot/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/xiaohai1222/WMS-Copilot/actions/workflows/ci-cd.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)
![Next.js 16](https://img.shields.io/badge/Next.js-16-000000)
![PostgreSQL pgvector](https://img.shields.io/badge/PostgreSQL_16-pgvector-4169E1)
![Docker Compose](https://img.shields.io/badge/Docker-6_Services-2496ED)

面向跨境电商云仓（OMS / WMS / TMS）的 AI 运维排障与代码溯源工作台。围绕订单异常、库存核销、物流轨迹与费用对账等高频运维场景，打通「大规模分片多库只读排查 → 跨仓代码调用链定位 → 规则库溯源 → 人工审批建单」流程。

仓库内置脱敏演示数据、规则知识库与沙箱代码库，配置模型 API Key 后即可在本地运行完整流程；同时支持在管理后台接入外部只读数据库与代码仓。

---

## 系统架构

![WMS-Copilot 系统架构图](docs/assets/arch-wms-copilot.svg)

---

## 核心能力与技术细节

- **有状态编排与人工审批（LangGraph + HITL）**：基于 LangGraph 8 节点状态机与 PostgreSQL Checkpointer 实现会话持久化与断点恢复；历史相似案例经 L1 检索命中后直接复用结论，跳过重复查库。涉及赔付、调账等工单创建操作时，通过 `interrupt()` 挂起等待人工核对，确认后由网关校验身份与幂等键写入工单表。
- **大规模分片数据只读护栏（Safe Multi-DB MCP）**：面向大规模分片业务与日志数据的只读排查场景，独立 FastMCP 服务串联 8 道安全防线——① 连接池与并发信号量限流、② `sqlglot` AST 静态安检（仅放行单条 `SELECT`，禁 `SELECT *` 与前导通配模糊查询）、③ `EXPLAIN` 前置拦截全表扫描、④ 分片路由收敛、⑤ 会话 `READ ONLY` 与超时/结果集熔断、⑥ 单轮查库频次与缓存控制、⑦ 只读账号与敏感列脱敏、⑧ 全量 SQL 审计落盘（敏感字段脱敏后记录）；配合语义 Schema 检索与单轮护栏内受控自愈，避免模型盲写 SQL 影响数据库稳定。
- **离线 AST 跨仓代码图谱（Code Graph MCP）**：基于 Tree-sitter（Java / JavaScript / Vue）与 MyBatis 解析器离线构建 SQLite 代码图谱，支持版本化原子切换保旧；打通「前端页面交互 → HTTP 接口 → 后端服务 → 数据表」正反向调用链检索，替代低效的全文扫盘。
- **混合检索 RAG 与案例沉淀**：Markdown 父子分块与业务编码保留分词，`pgvector` 向量与 BM25 并行召回 → RRF 融合 → Rerank 重排，正文 `[1][2]` 角标联动右侧规则原文高亮；排障结论支持一键沉淀为公共案例与多角色批注，供后续同类问题 L1 命中复用。
- **多角色权限隔离与流式脱敏（RBAC + SSE Guard）**：按业务与技术角色隔离可见范围，业务视角仅输出脱敏结论与处理建议，技术视角可按需展开代码证据与调用链；SSE 流式输出与历史回放共用同一套行级缓冲脱敏机制，防范凭据、底层表结构或内部工具信息在首包与增量阶段泄露。

---

## 界面展示（仓储助手）

> **[待补截图 1 | `docs/assets/wms-workbench-rca.png`]**：研发视角排障主界面（展示折叠后的中文工具调用记录、排查结论及展开的代码调用链定位）。
>
> **[待补截图 2 | `docs/assets/wms-role-isolation.png`]**：客服/业务视角脱敏回答（无底层表名与 SQL）、索要源码拦截效果及右侧规则原文高亮溯源。
>
> **[待补截图 3 | `docs/assets/wms-admin-console.png`]**：`/admin` 管理后台（多数据源挂载、代码仓图谱索引或案例/统计管理）。

---

## 实测数据

| 维度 | 实测结果 | 口径说明 |
| :--- | :--- | :--- |
| **本地 MCP 单次调用耗时** | `1500–4600 ms` → `40–64 ms` | 本地回环连接池、禁代理与并发优化前后对比 |
| **首字延迟（TTFT）** | `10.11 s` → `6.65 s（冷）/ 2.42 s（热）` | RAG 后台预热与流式链路优化前后对比 |
| **离线 AST 代码图谱** | 5,000+ 源码文件 `34.2 s` 建图；单次图谱查询 `< 20 ms` | 对比全文正则扫盘单次约 `12 s`（仅计代码检索耗时，不含 LLM 推理） |
| **40 题内置评测集** | 工具调用 `40/40` 命中（0 误调写接口）；Judge 均分 `93.75%` | 内置演示集单轮 5 并发 LLM-as-a-Judge 评测；混合重排较纯向量检索（`92.50%`）提升 `+1.25 pt` |
| **安全护栏与权限回归** | SQL 护栏、角色越权、流式/回放脱敏专项回归全部通过 | 覆盖无条件全表扫描拦截、越权拒访与多轮追问场景 |

---

## 配套研发工具

仓库内置两套与业务代码解耦的本地效率工具（随 Git 跨电脑同步，仅本机运行不暴露公网）：

### 1. 多智能体调度平台（`.agent-hub/` · 本地 `:8200`）

![Agent Hub 调度与治理流程图](docs/assets/flow-agent-hub.svg)

- **Pre-tool Hook 硬门禁**：默认只读，获批后放行对应写入；高危写库、破坏性 Git、`.env` 与冻结配置直接硬拒，按上下文占比（70%/85%/95%）触发压缩/交接提醒。
- **额度感知与互斥调度**：探测本机在线 CLI 与 5H/24H 配额，命中 429 自动冷却切流；默认单路，仅写边界互斥且省时明显时按 `owned_files` 并发。
- **双审与账本取证**：高风险改动强制串行前置审、初审、验收、Codex 终审（无阻塞超 90s 可降级、有阻塞禁降级，超 2 轮交人裁决，修复后重走初审/终审与验收）与真机实测，完工后查真实日志输出耗时与 Token。

```powershell
python .agent-hub/bin/hub.py plan --host antigravity     # 查看本机实时路由
python .agent-hub/bin/ui_server.py --port 8200           # 启动 Web 调度看板
```

> **[待补截图 4 | `docs/assets/agent-hub-overview.png`]**：新版 `:8200` 调度台上半部分（智能体池、文件租约锁与「用量与额度」Tab）。
>
> **[待补截图 5 | `docs/assets/agent-hub-tasks.png`]**：新版 `:8200` 调度台下半部分（当前任务监控与「历史任务」Tab）。

### 2. 本地一键启停控制台（`dev-control/` · 本地 `:17332`）

单页静默托管本地全栈服务（PostgreSQL、Langfuse、MCP、Agent API、Next.js、Agent Hub）：
- 无黑框一键启停/重启、`/api/ready` 真实端口探活与状态监控，支持生成桌面快捷方式；
- 内置双路同屏「实时运行监视器」（左路 Agent API 请求流，右路 Agent Hub 多智能体派单实况），支持日志自动脱敏与跟随滚动。

```powershell
node dev-control/server.cjs                              # 启动控制台 http://127.0.0.1:17332
powershell -ExecutionPolicy Bypass -File dev-control/install-shortcut.ps1  # 创建桌面图标
```

> **[待补截图 6 | `docs/assets/dev-control-console.png`]**：新版 `:17332` 一键启停控制台与双路脱敏实时日志监视器。

---

## 快速启动

### 生产环境（Docker 6 容器一键启动）

```bash
cp .env.example .env                                     # 填入 LLM / Embedding / Rerank Key
docker compose --env-file .env -f infra/docker-compose.prod.yml up -d --build
docker compose --env-file .env -f infra/docker-compose.prod.yml exec agent wms-ingest
```

启动后直接访问 `http://127.0.0.1`（工作台）、`http://127.0.0.1/evals`（评测看板）、`http://127.0.0.1:3100`（Langfuse）。

### 本地开发与测试

```powershell
node dev-control/server.cjs                              # 一键拉起本地全栈服务
apps\mcp-server\.venv\Scripts\pytest.exe apps\mcp-server\tests -v
apps\agent\.venv\Scripts\pytest.exe apps\agent\tests -v
```

---

## 目录概览

```text
├── apps/
│   ├── mcp-server/      # FastMCP 服务：Safe Multi-DB 8 道护栏 + Tree-sitter AST 代码图谱
│   ├── agent/           # FastAPI SSE 网关、LangGraph 8 节点编排、Hybrid RAG 与流式脱敏
│   └── web/             # Next.js 16 工作台、案例库与 /admin 管理后台
├── infra/               # 生产 6 容器 Compose、Nginx SSE 反代与幂等 SQL 迁移
├── data/                # 脱敏规则文档、演示沙箱与内置评测集
├── evals/               # 并发评测脚本与端到端验收工具
├── .agent-hub/          # 本地多智能体调度中心（:8200）
├── dev-control/         # 本地全栈一键启停控制台（:17332）
└── .github/workflows/   # GitHub Actions CI 质检 + VPS 自动滚动部署
```

- 架构与 SSE 协议：[docs/architecture.md](docs/architecture.md)
