# WMS-Copilot 跨机交接文档（2026-12-15 晚）

## 一、当前分支与最新基线
- **当前分支**：`feat/rca-engine-refactor`
- **今日（2026-12-15 公司白班）已完成并验证通过的 3 大块**：
  1. **任务 A + B（P1 交互收口与 A2 少库加固）**：
     - 前端连续同类工具调用自动折叠与可读子目标摘要（`apps/web/components/chat/tool-call-card.tsx`、`activity-capsule.tsx`）；
     - 客服视图提示词收口（`apps/agent/src/wms_agent/graph/prompts.py`：严禁臆断分表与平铺底层表名「转研发排查单」）；
     - 诊断软超时与 A0 观测修复（`app.py`、`nodes.py`、`run_a0_baseline.py`）；
     - A2 `order_playbook.py` 缺 `order_log` 降级与权限优先拦截加固；
     - `AGENTS.md` 持久化「主控初审与 Codex 终审严格串行」。
  2. **数据层四支柱彻底重构（借鉴 WrenAI + Vanna 2.0）**：
     - MCP 两阶段 Schema 检索与先归并后游标分页导出 `export_datasource_catalog`（`safe_db.py`、`server.py`）；
     - PG `infra/migrations/008_datasource_semantic_catalog.sql` + 增量同步/混合召回/注入清洗（`schema_catalog.py`、`routes_resources.py`）；
     - `conversation_slots` 多轮槽位继承防“服务是 1008”失忆（`state.py`、`guards.py`、`nodes.py`）；
     - SQL 单轮限 1 次重走护栏自愈。已在公司 6 库实跑同步落库 **3,558 张逻辑表**。
  3. **B1-1 AST 代码图谱底座**：
     - 新增 `tree-sitter>=0.23.0`、`tree-sitter-java>=0.23.0` 与 `apps/mcp-server/src/wms_mcp/tools/code_graph/`（`java_parser.py`、`mybatis_parser.py`、`store.py`、`__init__.py`）；
     - 实现 4 表 SQLite 图谱、版本化 `.v{ts}.sqlite` + `.current` 原子指针切换与失败保旧、`Interface→Impl` 补边、MyBatis `<include>` + `sqlglot` 读写表提取；
     - 单测 `test_code_graph.py` **5 passed**，Codex 终审有条件放行；已在公司 `wms-api`（5,167 文件）实跑建图 **34.2s / 100% 解析 / 72,319 符号 / 746,201 调用边 / 3,092 表引用**，反向血缘抽检 `tb_task_order_batch` 命中 `OrderController2.updateSaveShippingGroup → TaskOrderBatchMapper.saveTaskOrderBatch`。

---

## 二、回家电脑拉代码后必做环境对齐（3 步）
1. `git pull --ff-only` 拉取最新 `feat/rca-engine-refactor`。
2. 安装 MCP 新增依赖：`apps/mcp-server/.venv/Scripts/python.exe -m pip install "tree-sitter>=0.23.0" "tree-sitter-java>=0.23.0"`。
3. 启动/重启服务（自动执行 `008` 迁移），对家里 14 库跑一次目录同步、对核心 Java 仓跑一次 B1-1 建图。

---

## 三、下一步直接开工清单（B1-2，仅 2 路并发，方案已过 Codex 审校）
- **W2a（`codex` / `gpt-6.3-astra`）**：`apps/mcp-server/src/wms_mcp/tools/code_explorer.py`、`apps/mcp-server/src/wms_mcp/server.py`
  - `locate_symbol_definition` 接入图谱优先+旧版回退；暴露 `build_repo_code_graph`、`trace_table_code_lineage`、`query_call_graph`（受 `authorize_datasource_call` 保护）。
- **W2b（`antigravity_subagent` / `inherit`）**：`apps/agent/src/wms_agent/mcp_client.py`、`apps/agent/src/wms_agent/graph/nodes.py`、`apps/agent/src/wms_agent/api/routes_resources.py`
  - 注册 Agent 图谱工具契约、读码提示词引导（含动态分表占位符如 `${ordertables}` 提示）与独立建图 API `POST /api/admin/workspaces/{workspace_id}/repos/{repo_id}/build-graph`。
- 完成后重启 `mcp` + `agent` 探活，用 `dev_li` / `support_chen` 在前端工作台亲测「数据层 + 代码图谱」全链路，再推进 Phase 2.4 双视角输出收官。

---

## 四、新会话开工第 1 步
1. 执行 `git pull --ff-only` 并完成上述第 2 节 3 步环境对齐。
2. 新会话只需告知 AI：“已拉取最新代码并装好 `tree-sitter-java`，请按 `.agent-hub/HANDOFF.md` 直接发车 B1-2。”
