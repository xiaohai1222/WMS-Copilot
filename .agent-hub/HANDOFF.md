# WMS-Copilot 跨机交接文档（2026-12-15 深夜 · 准备次日公司实测）

## 一、当前分支与最新基线
- **当前分支**：`feat/rca-engine-refactor`
- **2026-12-15 公司白班基线**（已合入并验证）：
  - 任务 A + B：前端连续同类工具调用折叠、客服视图提示词收口、诊断软超时与 A0 观测修复、`order_playbook.py` 降级加固、`AGENTS.md` 串行双审持久化。
  - 数据层四支柱重构：MCP 两阶段 Schema 检索与 `export_datasource_catalog`、PG `008_datasource_semantic_catalog` 增量同步与混合召回、`conversation_slots` 多轮槽位继承、SQL 护栏自愈（已在公司 6 库实跑同步 **3,558 张逻辑表**）。
  - B1-1 AST 代码图谱底座：`tree-sitter-java` + `code_graph/` 四表 SQLite 图谱与原子指针切换（已在公司 `wms-api` 实跑建图）。
- **2026-12-15 家庭晚班已完成并验证通过的 4 块成果**：
  1. **规则与手册重构**：
     - `AGENTS.md` 瘦身至 8.2KB（补齐 Git 保护、DB 迁移/审计、接管前停机核查、定向复审、实证交付红线）；
     - 新增按需手册 `docs/agent_playbook.md`，同步 `.agent-hub/bin/agy_hook.py` PreInvocation 心跳；
     - `test_agy_hook.py` **10/10 passed**，Codex 终审通过。
  2. **Wave 1（Phase 2.3 B1-2 AST 代码图谱全链路接线，8 路并发）**：
     - MCP 侧：`store.py` 活跃仓过滤与损坏容错、`code_explorer.py` `locate_symbol_definition` 图谱优先+旧版回退、`server.py` 暴露 3 个图谱工具；
     - Agent 侧：`mcp_client.py` 工具白名单与 180s 建图超时、`nodes.py` 读码提示词优先走图谱（含动态分表 `${ordertables}` 提示）、`routes_resources.py` 管理员建图 API；
     - 前后端：`app.py` 与 `tool-call-card.tsx` 工具中文标签与空结果/状态判定；
     - 验收：`test_code_graph.py` **5/5**、`test_graph_and_api.py` **32/32**、`tsc`/`eslint`、Codex 终审与定向复审全通过。
  3. **Wave 2（Phase 2.4 双视角 `dev_handoff` 研发交接单，6 路并发）**：
     - 后端：`state.py` + `handoff.py`（路径/凭证脱敏、严格要求异常数据才标记 `root_cause_confirmed`、生成可复制 Markdown）、`nodes.py` 与 `app.py` SSE/历史接口双重角色白名单隔离（`support`/`developer`/`admin` 可见，`operator` 零暴露）；
     - 前端：`types.ts`、`use-workbench.ts`、`dev-handoff-card.tsx`、`message-list.tsx`（去 AI 味 B 端折叠卡片 + 一键复制 + F5 回放持久化）；
     - 验收：`test_role_views_and_tenant_guard.py` + `test_graph_and_api.py` **58/58**、`tsc`/`eslint`、Codex 终审及阻断项修复复验通过。
  4. **Wave 3（本地落地与大纲同步）**：
     - 家里已补齐 `tree-sitter` 依赖、校验 `008` 迁移、对 `wms-api接口` 实跑建图成功、重启并探活 `mcp`/`agent`/`web`（HTTP 200），同步更新 `docs/04_V2_AI执行大纲与阶段任务清单.md`。

---

## 二、明天到公司电脑无缝衔接（3 步）
1. `git pull --ff-only` 拉取最新 `feat/rca-engine-refactor`（公司白天已装 `tree-sitter-java`、已跑 6 库目录同步和 `wms-api` 建图，无需重装）。
2. 重启核心服务使新代码生效：`node dev-control/manager.cjs restart mcp`、`node dev-control/manager.cjs restart agent`、`node dev-control/manager.cjs restart web`，确认 `8101`/`8100`/`3001` 探活返回 `200`。
3. 如需给公司其他 Java 仓补建代码图谱，直接调用管理端建图接口 `POST /api/admin/workspaces/{workspace_id}/repos/{repo_id}/build-graph`。

---

## 三、明天公司首要任务（先实测，后复盘推进）
1. 打开 `http://localhost:3001` 做 **3 角色端到端人工验收**（4 步清单）：
   - **客服（`operator`）**：确认纯业务人话，严禁出现「研发交接单」卡片或底层表名/路径。
   - **运维/研发/管理员（`support`/`developer`/`admin`）**：确认命中代码图谱、展示可折叠「研发交接单」卡片、一键复制 Markdown 正常。
   - **F5 刷新持久化**：确认历史对话中的交接卡片保留，切回 `operator` 仍严格不可见。
   - **边界回退**：查未建图仓库确认平滑退回旧查法不中断。
2. 若测出问题当场定位修复；若全部通过，执行一次 **Phase 2.3 + 2.4 阶段综合面试复盘** 并静默写入 `docs/interview_qa.md`。
3. 随后按 `docs/04_V2_AI执行大纲与阶段任务清单.md` 推进下一阶段收官任务。

---

## 四、新会话开工第 1 步
新会话只需告知 AI：
> “已到公司拉取最新代码并重启服务，请按 `.agent-hub/HANDOFF.md` 协助完成 3 角色人工验收，验收通过后做 Phase 2.3+2.4 综合面试复盘并推进下一步。”
