# E2E 修复契约（2026-12-12，三角色端到端验收红灯修复）

> 所有执行体只改自己分片里列出的文件。验收脚本：`evals/e2e_role_acceptance.py`（总控统一跑，Worker 不必跑）。
> 基线：17/28 通过，原始事件见 `evals/reports/e2e_20261212_205559/`。
> 「去 AI 味」红线：低饱和中性色 + 1px 细边框，禁渐变/霓虹/Emoji/AI 套话，UI 文案用自然中文，不暴露英文工具名与内部代号。

## C1 运营 tool_end 脱敏时间线（app.py `_chat_event_data` L81-96）
- `operator` + `safe_readonly_query` 的 `tool_end.summary` 改为：
  `{"ok": bool, "row_count": int, "rows": [{"time": str|None, "title": str|None, "content": str|None}]}`
  - time ← 源行首个存在的 `operTime/createTime/create_time/updateTime/update_time/time`
  - title ← `title/action/status`；content ← `content/remark/message`（截断 200 字）
  - 其余字段（id、supplierId、companyId、taskId、oper、operId、warehouseId、SQL、datasource_name）一律丢弃，最多 20 行。
- 其它工具仍为 `{"ok": bool}`；`create_compensation_ticket` / `trigger_track_resync` 失败时额外保留 `message`。
- `_OPERATOR_TOOL_LABELS` 补 `create_compensation_ticket: 提交处理工单`、`trigger_track_resync: 同步物流轨迹`。

## C2 工具详情可见性只由后端决定
- 后端：`operator` 的 tool_start/tool_end 带 `hidden_details: true`；`support/developer/admin` 显式带 `hidden_details: false` 并下发完整数据。
- 前端 `tool-call-card.tsx`：是否展示详情只看 `tool.hidden_details`，删掉自带的角色判断（L161-163）。

## C3 历史会话可还原（app.py `GET /api/threads/{id}/state` L386-433）
- 响应新增：
  - `citations: list`，每项 `{index, chunk_id, doc_title, section, snippet, highlight}`（取 state.citations）
  - `tool_traces: list`，每项 `{call_id, tool, args, duration_ms, summary}`，按当前用户角色经 C1/C2 同一脱敏函数处理（运营拿到的是脱敏时间线，args 置空）
- 两者对应**最后一轮**回答；前端挂到最后一条 assistant 消息上。

## C4 工作区真实/Demo 标识（routes_v2.py `list_all_workspaces` L110-123）
- 每个工作区新增 `has_real_sources: bool` = 启用中（`is_active = TRUE`）的代码仓或数据源数量 > 0。
- 前端欢迎页：当前工作区 `has_real_sources=true` 时不展示 V1 Demo 场景卡片（`CB2026...`/`SKU-WH-...`）。

## C5 进度文案去内部术语（nodes.py）
- 所有 `node_status.label` 不得出现 `MCP`、`RAG`、`Hybrid`、`rerank`、`LangGraph`（涉及 L307、L312、L341、L664、L751 等）。示例：「正在查询业务数据…」「查询完成（共 N 次）」「正在检索规则文档…」。

## C6 真实工作区隔离 V1 Demo 知识库（nodes.py）
- `data/kb_docs/` 全部 6 份都是 V1 模拟文档。
- 新增 `_workspace_has_real_sources(workspace_id)`（口径同 C4）。为 True 时：
  - `router_node`：`rule_only` 意图改走排查分支（`diagnose_agent_node`），即 route_intent 改为非 rule_only 的现有值；
  - `rag_node` 与 diagnose 内 RAG 预热：直接跳过检索，`citations = []`，label「本工作区尚未接入规则文档」。

## C7 三角色提示词独立组装（prompts.py + nodes.py `synthesize_node` L1289-1300）
- 拆出中性公共底座：去掉 V1 账单示例（`CB202611200002`）、强制账单表头、强制「是否已建单」。账单表格规则改为「仅在涉及费用核对时」。
- operator = 底座 + 运营规则。运营**就是卖家/客户方运营本人**，直接用第二人称回答；禁止「建议回复口径」「可告知客户」「回复客户/卖家」；不拼 `_SYNTHESIS_BUSINESS_AUDIENCE_RULE`。
- support = 底座 + 客服专属受众规则（黑话禁令只约束「内部排查结论」「对运营/卖家回复话术」两段，「转研发排查单」允许写表名/字段/类名）+ 客服规则。
- developer/admin = 底座 + 研发规则。
- 保留 `_SYNTHESIZE_SYSTEM_PROMPT` 兼容导出。

## C8 研发读码链路（nodes.py `diagnose_agent_node`）
- L454 `max_tokens=256` → `1024`。
- 开发/管理员挂仓时 `max_steps` 8 → 10。
- 代码定位引导补一条：日志 `title` 是代码写死的文案，`content` 往往是拼接出来的。读码先用日志 `title` 原文（如「保存订单信息成功」）调 `search_code_symbol`，命中后用 `read_code_slice` 读上下文，再用 `locate_symbol_definition` 跟进被调方法（如 `calculateFrozenBill`）。不要搜 content 片段。

## C9 Agent 侧代码工具 schema 对齐 MCP（mcp_client.py `CODE_CHAT_TOOL_SCHEMAS` L73-143）
- MCP 真实签名（`apps/mcp-server/src/wms_mcp/server.py`）：
  - `search_code_symbol(query, repo_id?, max_results?)`
  - `read_code_slice(repo_id, rel_path, start_line, end_line)`（四个全必填）
  - `locate_symbol_definition(symbol_name, repo_id?, max_definitions?, body_lines?)`
  - `trace_cross_repo_flow(symbol, max_repos?, max_hits_per_repo?)`
- 现状 bug：schema 写的是 `file_path` / `limit`，导致 `read_code_slice` 每次都因缺 `rel_path` 失败（DEV1 实测）。
- 修复：schema 改为真实参数名；`call_code_tool` 兜底别名 `file_path→rel_path`、`limit→max_results`，`read_code_slice` 缺行号时默认 `1..150`、只给 start 时 end=start+149。

## C10 读码工具降噪与定义定位（code_explorer.py）
- `DEFAULT_IGNORE_DIRS` 加 `.metadata`、`.settings`。
- `DEFAULT_IGNORE_FILE_GLOBS` 加打包产物：`app.*.js`、`chunk-*.js`、`*.bundle.js`、`*.index`、`*.map`。
- `_locate_definitions_sync` L881 候选数 60 → 400，避免高频方法的调用点把定义挤掉。

## C11 查库预算按「单轮」计（safe_db.py）
- `_charge_turn` 窗口 `86_400` → `300` 秒（单轮请求超时 120s），对齐护栏 ⑥「单轮 ≤ 6 次」。
- 先查缓存再扣次：缓存命中不扣额度（L413 `_charge_turn` 移到缓存未命中分支）。

## 前端分片补充
- F1 `inspector-panel.tsx`：
  - 无引用但有业务速览数据时默认切到「业务速览」；空引用文案改「本次回答未引用规则文档」。
  - `PrivilegedDatasourceList` 改为紧凑行：每行一条 `时间 · 操作人 · 标题 · 内容`，空值/null 字段不显示；完整字段收进 `<details>` 「查看原始字段」。
  - `formatOperatorRow` 优先读 C1 的 `time/title/content`。
- F1 `tool-call-card.tsx`：
  - 按 C2 只看 `hidden_details`；
  - 代码类工具（search_code_symbol/locate_symbol_definition/trace_cross_repo_flow/read_code_slice）结构化展示为 `仓库 · 文件:行号 · 预览` 列表或切片头，不再 `JSON.stringify` 整坨输出。
- F1 `message-list.tsx`：运营角色不展示「运行信息（Trace / Token）」。
- F2 `use-workbench.ts`：还原历史时用 C3 的 `citations` / `tool_traces` 填到最后一条 assistant 消息（`citations`、`tools`），并重建右侧快照。
- F2 `welcome-panel.tsx` + `lib/types.ts`：按 C4 隐藏 Demo 卡片，类型补 `has_real_sources`、`citations`、`tool_traces`。
