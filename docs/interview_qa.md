# WMS-Copilot 面试防问穿题库（随阶段持续沉淀）

> 本文件按 Phase 同步累积：每完成一个阶段，提炼面试官最常深挖的架构/业务/工程问题与高分答题要点，确保你能把每一行设计讲透。

---

## Phase 0：系统架构与领域建模高频追问

### Q1：为什么这个项目选择「FastAPI + LangGraph + FastMCP + Next.js」前后端分离，而不是全部写在 Next.js 里？
- **高分答题思路**：
  1. **生态与团队分工**：Python 侧在 Agent 编排（LangGraph）、评测（Ragas）、文档解析和模型工具链上生态最成熟；Next.js 擅长做流式 Agentic UI、状态卡片和交互体验。
  2. **MCP Server 独立部署的价值**：把业务查询与写操作抽成独立 `mcp-server` 进程后，工具层与 Agent 编排层解耦——同一套云仓 MCP 工具既可以给本项目的 LangGraph Agent 用，也可以直接接进 Cursor / Claude Desktop 或其他内部 Agent，不用重复写 Glue Code。
  3. **生产隔离**：前后端分离通过标准 SSE 事件协议通信，后端可独立扩缩容、独立做限流与超时治理。

### Q2：为什么数据库选 PostgreSQL 一库多用（业务表 + pgvector + LangGraph Checkpointer），而不是单独再上 Milvus + MongoDB？
- **高分答题思路**：
  1. **控制中小规模系统的运维复杂度**：本场景知识库切片规模在万级到十万级以内，`pgvector` 配合 HNSW 索引的召回延迟完全满足毫秒级要求，不需要为了“堆技术名词”引入 Milvus/ES 等重型组件。
  2. **事务与过滤优势**：业务元数据和向量在同一个 PostgreSQL 里，天然支持租户隔离、规则版本过滤和事务一致性，也直接复用了 LangGraph 官方原生的 `AsyncPostgresSaver` 做线程检查点持久化。
  3. **演进边界（加分点）**：顺便补充“如果未来知识库扩张到千万级切片或需要高并发多维聚合检索，再把检索层平滑迁移到 Qdrant / Milvus + OpenSearch”，展现架构权衡能力。

### Q3：你的业务场景里为什么特意区分热表 `orders` 和归档表 `orders_archive`，以及 `sku_mappings` 允许 `warehouse_sku` 为空？
- **高分答题思路**：
  1. **真实业务痛点驱动 Agent 设计**：跨境云仓订单量极大（千万级月单），生产中通常半年归档一次历史库；运营经常报障“系统搜不到单”，让 Agent 自动先查热表、未命中再下钻归档库，能直接消灭大量低价值客服/研发排查工单。
  2. **多店铺 SKU 映射留存机制**：跨境卖家同一个货在 Amazon/Shopify/TikTok 店铺 SKU 命名经常不同，系统允许未映射 SKU 的订单先落库停留在 `PENDING_AUDIT`（待审核）而不是直接拒单丢单，Copilot 可以精准识别这类卡单并辅助定位历史已映射的同款仓内 SKU。

---

## Phase 1：MCP Server（Model Context Protocol）高频追问

### Q4：MCP 和传统的 OpenAI Function Calling 有什么本质区别？为什么不直接在 LangGraph 里写几个 `@tool` 函数？
- **高分答题思路**：
  1. **定位不同（协议标准 vs 模型能力）**：Function Calling 是大模型输出结构化工具调用请求的能力（紧耦合于某个 Agent 代码仓库）；MCP 是 Anthropic 主导、行业通用的 **Client-Server 开放协议（基于 JSON-RPC 2.0）**，统一规范了工具发现（`tools/list`）、工具执行（`tools/call`）、只读资源暴露（`resources/read`）和 Prompt 模板。
  2. **解决 M×N 集成爆炸问题**：在本项目里，把云仓的订单、归档库、账单、库存快照、物流轨迹封装成独立的 `wms-copilot-mcp` 服务后，不仅可以给自己的 LangGraph Agent 动态接入，还能零改动接入 Cursor / Claude Desktop / 其他内部 Agent；业务表结构变化只需发版 MCP Server，Agent 编排层无需改代码。
  3. **进程与权限边界更清晰**：数据库凭证、连接池、写库防重风控全部收敛在 MCP Server 内，Agent 只拿最小化的协议接口。

### Q5：MCP 有哪些传输模式（`stdio` / `SSE` / `Streamable HTTP`）？为什么这个项目选用 `Streamable HTTP`？
- **高分答题思路**：
  1. **`stdio`**：适合本地桌面工具（如 Claude Desktop 启动本地子进程），通过标准输入输出通信，无法跨机器部署或多租户复用。
  2. **旧版 HTTP+SSE（2024-11 规范）**：需要维护 `/sse` 长连接和 `/messages` POST 两个分离端点，在 Nginx/CDN/K8s 网关下对无状态扩缩容与断线重连不友好。
  3. **`Streamable HTTP`（2025+ 官方推荐规范）**：统一收口到单一端点（如 `/mcp`），普通请求可直接返回 JSON，需要长耗时进度推送时再按需升级为流式 SSE，天然兼容负载均衡、云原生容器部署以及 `langchain-mcp-adapters`，最契合本项目前后端与微服务分离的架构。

---

## Phase 2.3 / 2.4 收尾：双视角流式脱敏、防扫表早停与 AST 图谱

### Q6：流式 SSE 输出场景下，如何防止“首包或中间分片瞬时泄露”内部运行态字段或敏感凭据？
- **高分答题思路**：
  1. **行级缓冲 + 安全标点切分**：不能等整段生成完再脱敏（会丧失流式体验），也不能来一个 token 发一个 token（`audit_log_id`、`estimated_rows`、未闭合引号凭据会被切碎）。我们在 `guards.py` 实现行级流式缓冲器（`_flush_tech_line_buffer` / `_flush_support_line_buffer`），仅在换行或超过 120 字符且遇到安全标点时发射，且末尾保留至少 64 字符缓冲窗口。
  2. **围栏内外双轨策略 + 保守脱敏**：代码块围栏内保留普通代码变量语义，仅清洗明确内部字段；凭据脱敏区分“闭合引号（精确截断保留同行相邻业务字段）”与“未闭合引号（保守遮罩到行末绝不残留）”。
  3. **终稿与历史回放一致**：`get_thread_state` 历史回放复用同一套脱敏函数，确保实时流、终稿与刷新回放 100% 一致。

### Q7：面对千万级 100 分表，如何防止 Agent 陷入死循环探表或无条件全表扫描？
- **高分答题思路**：
  1. **入口硬拦截 + 槽位防继承**：`is_full_table_scan_request` 在路由与租户检查前置拦截无条件全表扫描，且不继承历史会话中的租户上下文，防止通过多轮追问绕过。
  2. **连续无命中早停**：在 `diagnose_agent_node` 中按轮次聚合统计，连续 2 轮无有效命中时引导收口，连续 4 轮强制早停，并将终止状态汉化后交由 `synthesize_node` 生成诚实结论。

### Q6：如果以后业务扩展到 50–100 个 MCP 工具，模型 Prompt 膨胀、选错工具怎么办？
- **高分答题思路**：
  1. **分层路由 + 按需绑定（Tool Scoping）**：在 LangGraph 的 `router_node` 先做意图分类（如“账单排障” vs “物流查件” vs “库存审计”），每个子图/节点只动态绑定对应业务域的 3–5 个工具，而不是一股脑把 100 个工具 Schema 塞进 Prompt。
  2. **工具检索（Tool RAG / Semantic Tool Selection）**：将每个 MCP Tool 的 `name + description` 做向量索引，运行时先根据用户问题召回 Top-K 最相关工具再交给 LLM。
  3. **高内聚粗粒度工具设计**：例如本项目的 `get_order_detail` 内部自动联合租户余额、SKU 映射并完成“热表 → 半年归档表”下钻，而不是拆成 4 个碎接口让模型多轮来回拼装，既省 Token 又降延迟。

### Q7：MCP Server 里同时有只读工具和高危写工具（`create_compensation_ticket`），你怎么防止模型产生幻觉乱写库、造成财务资损？
- **高分答题思路（风险分级 + 三层纵深防御）**：
  1. **工具三级风险分级**：把 MCP 工具明确划为 3 类——① 纯只读查询（`get_order_detail` 等 5 个，直接放行给诊断 Agent）；② 低风险异步动作（如 `trigger_track_resync` 轨迹补拉，幂等/可防呆拦截已妥投单）；③ 高危财务写库（`create_compensation_ticket`，绝对禁止模型静默触发）。
  2. **编排层硬拦截（HITL）**：Agent 的排查节点只挂载只读/低风险工具，绝不直接暴露财务写工具给 ReAct 自主循环；写工单必须由 `action_proposal_node` 产出提案并触发 LangGraph `interrupt()` 人工审批确认后，由确定性的 `execute_action_node` 执行。
  3. **工具层强校验 + 审计留痕（Defense in Depth）**：即便绕过编排层直接调用 MCP Server，工具内部仍有 **Pydantic 强类型校验**（枚举、非负金额、必填规则依据）、**单笔金额风控上限**（如 `50000` 元拦截）、**租户存在性核验**与**同订单同类型在途工单防重幂等校验**（`DUPLICATE_OPEN_TICKET`）；落库强制写入 `rule_citation`、`approved_by` 和 LangGraph `thread_id`，全链路可回溯。

---

## Phase 2：企业级 Hybrid RAG + Rerank 引擎高频追问

### Q8：为什么你们的 RAG 采用“Markdown 标题结构化 + Parent-Child 父子分块”，而不是直接按固定 500 字切块？
- **高分答题思路**：
  1. **解决“检得准”与“看得全”的天然矛盾**：切片太大（如 1000 字），一段里混了多个条款，向量语义会被稀释，召回精度下降；切片太小（如 200 字），容易把“赔付公式”和“300 元封顶上限/免责例外条款”切到两个块里，导致大模型断章取义乱算钱。
  2. **Parent-Child 架构分工**：用紧凑的 **Child Chunk（约 200–280 字，并拼入文档+章节标题前缀消除代词歧义）** 去算向量和做 BM25 精准召回；命中后把所属的 **Parent Chunk（完整小节）** 喂给大模型推理，既保证召回精准又保证条款完整。
  3. **按父小节去重**：在最终组装 Top-N 时按 `(doc_key, section_title)` 去重，防止同一小节的 2 个重叠子块占满 Top-3 浪费上下文窗口。

### Q9：纯向量检索（`vector_only`）在云仓业务里有什么短板？BM25 + RRF + Rerank 各自解决什么问题？
- **高分答题思路**：
  1. **纯向量的短板（专有编码盲区）**：Embedding 模型擅长语义泛化（“超时未上网”≈“多天没轨迹”），但对业务专有编码（如 `BOX-M`、`SELF_PACKAGED`、`SKU-WH-9001`、`BILLING_ADJUST`、`4PX`、`[TRUNCATED]`）的精确字面匹配非常弱，经常召回语义相似但编码不对的条款。
  2. **中英混合 BM25 补齐精确匹配**：我们对英文/数字/连字符/下划线业务编码用正则完整保留，中文走 `jieba` 搜索引擎模式分词，确保查 `BOX-M` 或 `SELF_PACKAGED` 时关键词检索直接拉到榜首。
  3. **Rerank（Cross-Encoder，本项目为 `qwen3.7-text-rerank`）做深度精排**：双塔 Embedding 独立编码 Query 和 Doc，缺乏词级交叉注意力；Cross-Encoder 把 `(Query, Doc)` 拼在一起做全注意力语义交互打分，把粗排 Top-12 里真正回答问题的条款精准推到 Top-3，大幅压低无关噪声。

### Q10：为什么用 RRF（倒数排名融合）合并向量和 BM25，而不是直接 `0.7 × 向量分 + 0.3 × BM25分`？
- **高分答题思路**：
  1. **量纲与分布完全不同**：向量余弦相似度通常集中在 `0.4 ~ 0.9` 窄区间，而 BM25 分数是无上界的正实数（可能从 `1.5` 到 `35.0`），直接线性加权必须做复杂的 Min-Max 归一化，且极易受极端值干扰、换一批文档权重就失效。
  2. **RRF 的工程鲁棒性**：$\text{RRF}(d) = \frac{1}{k + \text{rank}_{\text{vec}}} + \frac{1}{k + \text{rank}_{\text{bm25}}}$（经典常数 $k=60$）只依赖两路召回的**排名位次**而非原始分值，零调参成本、免归一化，既能放大“两路都排前列”的高置信文档，也能把“仅在 BM25 排第 1 的精确编码文档”稳稳送进 Rerank 候选池。

### Q11：如何保证前端原文高亮不漂移？如果线上 Rerank API 突然超时或 5xx 怎么兜底？
- **高分答题思路**：
  1. **原文高亮零漂移**：入库分块时直接在原始 `raw_content` 上通过字符游标计算 `char_start` / `char_end`，并断言 `raw_content[char_start:char_end] == child_content`；用于向量化的“标题增强前缀”只存在临时文本里，绝不污染原文偏移。前端抽屉调 `GET /api/kb/chunks/{chunk_id}` 直接按偏移切片高亮。
  2. **Rerank 故障优雅降级**：`RerankClient` 做了超时控制与异常捕获，一旦外部 API 返回 4xx/5xx 或超时，自动记录告警日志并无缝降级返回 RRF 融合排序结果（标记 `rerank_applied = False`），宁可精度小幅波动也绝不让整个运维 Copilot 报错中断。

---

## Phase 3：LangGraph 状态机、HITL 人工审批与 SSE 流式网关高频追问

### Q12：LangGraph 的 `State`、`Reducer`、`Checkpointer` 和 `interrupt()` 底层是怎么协同工作的？服务重启后待审批工单为什么不会丢？
- **高分答题思路**：
  1. **State + Reducer 防覆盖**：`AgentState` 就像状态机的共享上下文；`messages` 用 `add_messages` 追加、`tool_traces` 用自定义 `call_id` 去重合并 Reducer、`usage` 用累加 Reducer，保证多节点并发或重试时不会互相覆盖状态。
  2. **PostgreSQL Checkpointer 持久化快照**：图每走完一个节点（Superstep），LangGraph 都会把完整的 State 快照按 `thread_id` 序列化写入 PostgreSQL（`checkpoints` / `checkpoint_writes` 表）。
  3. **`interrupt()` 断点恢复闭环**：当 `human_approval_node` 执行到 `interrupt(payload)` 时，LangGraph 会抛出内部中断信号、将当前节点位置与挂起参数落库到 PG 并释放 HTTP 连接。哪怕此时后端服务重启，前端点【批准执行】调用 `POST /api/chat/resume` 时，后端用同一个 `thread_id` + `Command(resume=...)` 从数据库加载断点快照并精准唤醒该节点继续往下跑。

### Q13：如果用户只是问“帮我核对一下账单，只查不写”，Agent 会不会误弹审批卡片打断体验？你们是怎么控制 HITL 触发边界的？
- **高分答题思路**：
  1. **显式触发门控 + 只读否定词优先**：在 `router_node` 设置双层门控——只要语句包含“只读/只核对/只查不写/不要建单/复核摘要”等否定词，强制 `wants_ticket_action=False`；只有用户明确提出“建单/发起调账/申请赔付/提交修复/工单提案”时才放行进入 `action_proposal_node`。
  2. **异常事实与防重二次校验**：即便用户要求建单，`action_proposal_node` 仍会核验是否存在真实异常（正常单对照组与超过半年的归档只读单绝不建单），并核查 `list_related_tickets` 确认无同单同类型在途工单，通过后才进入 `human_approval_node`。

### Q14：前端审批卡片提交时传了 `approved_by` 和 `tenant_code`，你怎么防止前端抓包伪造审批人或偷梁换柱跨租户建单？
- **高分答题思路**：
  1. **零信任客户端身份字段**：网关层 `ResumeTicketPayload` 直接忽略请求体中的 `approved_by`，强制由服务端受信任鉴权依赖（`get_verified_operator`）从可信网关 Header/会话中解析权威 `operator_id` 与 `allowed_tenants` 白名单并覆写注入。
  2. **Checkpointer 权威提案比对防篡改**：`POST /api/chat/resume` 在唤醒图之前，先从 PostgreSQL Checkpointer 读出原始挂起的 `pending_action`，强制校验提交的 `tenant_code` 和 `order_no` 与权威提案一致且在操作人租户白名单内，任何篡改直接返回 HTTP 403（`TENANT_TAMPERED` / `TENANT_ACCESS_DENIED`）。
  3. **数据库级原子防重 + 幂等键**：落库时带上基于 `thread_id` 生成的稳定 `idempotency_key`，配合 PostgreSQL 部分唯一索引（`uq_tickets_active_order_type` / `uq_tickets_active_biz_key`），彻底杜绝并发双击和网络超时重试导致的重复赔付。

### Q15：FastAPI 怎么把 LangGraph 多节点执行过程、工具调用耗时、原文引用和 LLM 打字机 Token 统一转成前端 SSE 流？
- **高分答题思路**：
  1. **LangGraph `stream_mode=["custom", "updates"]`**：在各节点内部通过 `get_stream_writer()` 主动推送 `node_status`、`tool_start`、`tool_end`、`citations` 以及 `llm.astream()` 产出的实时 `token`；网关同时监听 `updates` 中的 `__interrupt__` 信号，一旦捕获立刻推送 `interrupt_approval` 并结束本次 SSE 流。
  2. **严格协议契约**：每个事件统一编码为 `event: <type>\ndata: <json>\n\n`，`tool_start`/`tool_end` 用唯一 `call_id` 成对关联，并关闭代理缓冲（`X-Accel-Buffering: no`），前端直接用状态机 Reducer 无缝渲染时间轴、工具卡片、高亮抽屉和 HITL 审批卡片。

### Q16：为什么给 Agent 新增了 `get_operation_logs`（全链路操作日志）只读工具，却强调“按需调用”并把输出改成面向客服/仓库的四段大白话？
- **高分答题思路**：
  1. **按需查日志（成本、延迟与 0 误调平衡）**：纯业务流程咨询（如“面单打不出来归哪个模块管？”）直接走 `router_node → Hybrid RAG` 命中《业务流程与模块排障定位手册》，0 次调数据库工具；只有具体单据/货号异常时才按需拉取 `order_operation_logs` 时间线，串联起 `wms-api`（收单）、`wms-exe`（审单与仓内出库）、`wms-run`（异步计费/轨迹/快照/归档）的客观证据。
  2. **面向业务一线去技术黑话**：在 `synthesize_node` 提示词层硬禁止暴露内部工具函数名和未翻译英文枚举（如 `PENDING_AUDIT` / `create_compensation_ticket`），统一输出“一句话结论 → 关键日志时间线 → 流程与代码根因定位 → 下一步怎么办”，既让客服和仓库一眼看懂怎么回卖家、去哪操作，又能把后台服务模块名精准转给研发省去重复排查。
  3. **真实踩坑补充（种子脚本幂等 + LangGraph `astream` 中断竞态）**：① 给无业务唯一键的流水表（如 `billing_ledger` / `logistics_tracks` / `order_operation_logs`）用 `WHERE NOT EXISTS` 做好种子脚本幂等，避免二次执行翻倍；② 在 FastAPI 消费 `graph.astream()` 时，捕获 `__interrupt__` 后**切忌立刻 `break` 跳出循环**，必须让生成器自然结束以保证 PostgreSQL Checkpointer 完整提交断点写入，否则紧接着查状态恢复会出现竞态丢断点。


---

## Phase 4 + 并发 A/B 评测实战追问（2026-12-04）

### Q17：在接入 Langfuse 观测与 LangGraph 1.x 时踩过哪些真实的版本/协议坑？怎么做到前端 `trace_id` 与观测后台一一对应？
- **答法要点**：
  1. **服务端与 SDK 大版本协议割裂**：本地容器用 `langfuse/langfuse:2`（`/api/public/ingestion`），而 `pip` 默认拉取的 `langfuse 5.x` 走 OpenTelemetry `/api/public/otel/v1/traces` 直接报 404；锁定 `langfuse>=2.50.0,<3.0.0` 解决。
  2. **LangChain Core 1.x 跨版本适配**：`langfuse 2.x` 内部仍 `import langchain.callbacks.base`，而现代 LangGraph 仅依赖 `langchain-core 1.x`。我们在 `observability.py` 中用 30 行轻量兼容 shim 映射到 `langchain_core`，零额外引入重型旧 `langchain` 包即打通 8 层完整嵌套 Span 树。
  3. **Trace ID 精确对齐与费用估算**：先由网关生成 `trace_id` 显式调用 `client.trace(id=trace_id, session_id=thread_id, ...)` 再派生 `get_langchain_handler()` 注入 LangGraph `config["callbacks"]`，确保前端 SSE `done` 展示的 `trace_id` 与 Langfuse 面板 100% 同 ID；并向 Langfuse 注册自定义模型单价实现真实 Cost 估算，且所有 Langfuse 异常均降级告警，永不阻塞主 SSE 流。

### Q18：如何排查并优化 Agent 响应过慢与评测耗时过长的问题？（从 44 分钟压到 6 分钟的实测案例）
- **答法要点**：
  1. **用结构化 JSON 日志做毫秒级拆解，拒绝盲猜**：按 `trace_id` 聚合网关日志，发现 70% 耗时并非数据库或 MCP，而是单次 LLM 流式吐字长达 15–44 秒。
  2. **三刀精准提速（提速 7.3 倍）**：
     - 基准测试定位到中转模型默认开启隐藏 `thinking/reasoning` tokens（短题白烧 56+，长题白烧上千），默认透传 `enable_thinking=False`（支持环境变量热切），流式生成从 15–44s 压到 ~5s；
     - 优化 `diagnose_agent_node`：拿到足够工具事实后仅要求回复 2 字 `DONE` 并限制 `max_tokens=256`，保留多跳查证能力的同时砍掉 4–6 秒无用中间小结；
     - 评测器从单线程串行升级为 `asyncio.Semaphore(5)` 并发（严格保持原题序 + 写工具硬熔断），80 轮真实评测由 44 分钟压至 6 分钟且 0 报错、0 触发上游 429 限流。

### Q19：40 题黄金评测集实跑下来，`vector_only` 与 `hybrid_rerank` 的量化差距和边界发现是什么？
- **答法要点**：
  - 全量 40 题 0 报错完成：`Tool Call Accuracy` 均为 **100%**（0 误调写工具、0 误触发审批），规则/组合/防幻觉边界题均为 **100%**；
  - `Judge Score` 由 `92.50%` 提升至 `93.75%`（`+1.35%`），核心差异集中在复杂排障场景（`87.50% → 89.58%`），`hybrid_rerank` 在多笔费用/物流预警边界上纠偏明显；
  - 工程权衡透明：Rerank 仅增加约 1.5s P95 延迟（`32.7s → 34.2s`）和 2.7% 平均 Token，每题成本约 `$0.0005`；同时通过错题分析暴露了缺字段场景下“严禁自行补算尾程运费/确认丢件”的 Prompt 优化方向，形成完整的“开发 → 观测 → 评测 → 迭代”闭环。

### Q20：除关闭 Thinking 外，你在系统链路层做了哪些硬核性能工程优化把首字延迟压到 2.4 秒？
- **答法要点（实测数字说话）**：
  1. **本机回环禁代理 + 连接池复用**：排查发现 Windows 代理环境变量导致本机 `127.0.0.1:8101`（MCP）与 `127.0.0.1:3100`（Langfuse）绕行代理，单次工具调用飙至 `1.5–4.6s`。注入按事件循环隔离的持久 `httpx.AsyncClient(trust_env=False)` 后，MCP 单次调用直接从 **1500–4600ms 降至 40–64ms（降幅 97%）**；同时给 Embedding/Rerank/LLM 统一加 Keep-Alive 连接池消除重复 TLS 握手。
  2. **多路并发 + Singleflight 预热隐藏远程耗时**：① 单轮多 MCP 工具改 `asyncio.gather` 并发调用（仍按原序发 SSE 保持协议兼容）；② Hybrid RAG 的 `pgvector` 与 `BM25` 并行召回；③ 在诊断节点工具查完、等待 LLM 收尾的间隙，后台触发 `retriever.prefetch()` + singleflight 去重，进入 `rag_node` 直接复用在途结果，把原本 4.8s 阻塞压到 **0.34s（冷）/ 0.00s（120s TTL+LRU 热缓存）**。
  3. **端到端实测成果**：同单排查首字延迟从 `10.11s` 压到冷 `6.65s` / 热 `2.42s`（**-76%**），总耗时从 `15.12s` 压到冷 `10.59s` / 热 `6.60s`（**-56%**）。


---

## Phase 6 上线部署实战追问（2026-12-04）

### Q21：Docker 化与公网 HTTP/HTTPS 上线时，你真实踩过哪些排障坑？怎么解决的？
- **答法要点（全为真实上线踩坑经历）**：
  1. **Next.js 多阶段构建 + 环境变量时机**：开启 `output: "standalone"` 把镜像从 1GB+ 压至 ~150MB；`NEXT_PUBLIC_*` 在构建期静态打入前端 JS，改用 Nginx 80 端口同源反代 + `NEXT_PUBLIC_AGENT_API_URL=""` 后彻底解耦 IP/域名与构建镜像，同时消除 CORS 跨域。
  2. **Nginx 反代 SSE 流式卡死坑**：Nginx 默认开启响应缓冲会把 SSE 攒成整段吐出；在 `location /api/` 必须配 `proxy_http_version 1.1`、`Connection ""`、`proxy_buffering off`、`gzip off`、`X-Accel-Buffering no` 与 `proxy_read_timeout 300s`。
  3. **极简容器 Healthcheck 踩坑**：`langfuse:2` 精简镜像无 `wget` 且 Next.js 默认绑容器 ID 主机名而非 `127.0.0.1`，通过 `HOSTNAME=0.0.0.0` + `node -e "fetch(...)"` 零依赖探活实现 6 容器全 `(healthy)`。
  4. **公网 HTTP IP 安全上下文坑**：非 HTTPS 公网 IP 下浏览器禁用 `crypto.randomUUID()` 和 `navigator.clipboard`，通过 `getRandomValues` RFC4122 降级与 `execCommand('copy')` 兜底彻底解决。
