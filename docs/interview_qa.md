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
