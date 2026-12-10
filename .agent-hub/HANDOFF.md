# WMS-Copilot 跨时段交接（2026-12-10 下午 → 晚上）

## 1. 当前定位与目标
- **分支与基线**：`main` @ `f539d4f`（当前工作区有 23 个未提交改动文件，未 push）
- **当前阶段**：**Wave 2.3-A+（真库只读对话接入 + 敏感列防漏码 + 多服务商/多仓库/多卖家隔离 + 分角色视图过滤）**
- **暂不推进**：等本轮收尾并完成不同角色账号人工亲测后，再回写 `docs/04_V2_AI执行大纲与阶段任务清单.md` 并进入 Wave 2.3-B（Code Explorer MCP）。

---

## 2. 今天下午已完成的调整

### ① 公司本 5 个真实 MySQL 库环境对齐（仅本机，不进 Git，已亲测通过）
- 在本机 Docker `wms-private-mysql`（`127.0.0.1:13306`）创建专用只读账号 `wms_copilot_ro`，仅授予现有 5 库 `SELECT` 权限：`wms_config`（82 表）、`wms_logistics`（152 表）、`wms_order`（841 表）、`wms_order_history`（233 表）、`wms_stock`（2228 表）。
  - *注：`wms_queue.sql` 与 `wms_task.sql` 明确不导入（公司本磁盘空间有限）。*
- 已在 `.env` 配置 5 个 DSN 变量，并在 PG `workspace_datasources`（`workspace_id=1`，id 65~69）完成登记与三维度隔离列配置：
  - 服务商/租户 `tenant_cols`：`supplierId, supplier_id`
  - 仓库 `warehouse_cols`：`warehouseId, stockWarehouseId, warehouse_id, warehouseid`
  - 卖家 `seller_cols`：`companyId, company_id`（`companyId` 是卖家 ID，不是租户 ID）
- **验证状态（已实测通过）**：5 库均通过只读探活，`/admin` 护栏试跑全量实测通过（审计日志 id 46~54 正常）。

### ② 数据库迁移 & MCP 护栏加固（已实测通过）
- 新增并已在本机 PG 执行：`infra/migrations/006_user_data_scope.sql`（`users` 表新增 `data_scope JSONB`，`schema_migrations` 已登记 `006_user_data_scope`）。
- 已修改：
  - `apps/mcp-server/src/wms_mcp/guardrails.py`：敏感列掩码从精确同名升级为驼峰/下划线/数字边界分词匹配（防 `bindPhone`/`apiToken`/`access_token`/`defaultPassword`/`address1` 等漏码）；支持多服务商 `tenant_ids: list[str]`（兼容旧单值 `tenant_id`，空数组 + `scope_type="all"` 代表平台全局不限服务商，支持公司内部客服与同一拨运营管多套系统）。
  - `apps/mcp-server/src/wms_mcp/tools/safe_db.py`
  - `apps/mcp-server/tests/test_safe_db_guardrails.py`
- **验证状态（已实测通过）**：`pytest apps/mcp-server/tests/test_safe_db_guardrails.py -q` → **236 passed**。

### ③ 前端改造：`/chat` 分角色视图 + `/admin` 账号数据视角（编译已通过，待 lint 与页面实测）
- 共享类型与 API：`apps/web/lib/types.ts`、`apps/web/lib/api.ts`、`apps/web/lib/chat-reducer.ts`
- `/chat` 分角色工具展示：`apps/web/components/providers/workbench-state.tsx`、`apps/web/components/workbench/workbench.tsx`、`apps/web/components/chat/message-list.tsx`、`apps/web/components/chat/activity-capsule.tsx`、`apps/web/components/chat/tool-call-card.tsx`
- `/admin` 账号视角配置 & 多服务商试跑：`apps/web/components/admin/users-panel.tsx`、`apps/web/components/admin/datasources-panel.tsx`（支持给账号配置 `scope_type` + 多 `tenant_ids`/`warehouse_ids`/`seller_ids`，护栏试跑支持逗号填多个服务商 ID 或留空）
- **验证状态**：`npx tsc --noEmit` 已通过；`npm run lint` / `npm run build` **未验证**。

### ④ 后端 `apps/agent` 多库对话接入与角色过滤（代码主体已落盘，**未验证 & 单测未补完**）
- 下午 `codex` 在被手动终止前已写完 9 个文件的主体改动：
  - `apps/agent/src/wms_agent/api/auth.py`（`normalize_data_scope`、`AuthenticatedUser`/`VerifiedOperator` 透传 `data_scope`）
  - `apps/agent/src/wms_agent/api/schemas.py`（`UserDataScope`、`SqlDryRunScopeContext` 兼容 `tenant_id` 与 `tenant_ids`）
  - `apps/agent/src/wms_agent/api/routes_v2.py`（登录/注册/管理员增改查用户读写 `data_scope`）
  - `apps/agent/src/wms_agent/api/routes_resources.py`（`dry_run` 透传 `exclude_unset=True` 兼容旧单测）
  - `apps/agent/src/wms_agent/api/app.py`（`_chat_event_data` 对非 `admin`/`developer` 角色脱敏 `tool_start`/`tool_end` SSE）
  - `apps/agent/src/wms_agent/mcp_client.py`（新增 `DATASOURCE_CHAT_TOOL_SCHEMAS` 精简工具定义）
  - `apps/agent/src/wms_agent/graph/state.py`（`AgentState` 新增 `user_role`、`data_scope`）
  - `apps/agent/src/wms_agent/graph/nodes.py`（`diagnose_agent_node` 接入活跃数据源并由服务端强制注入 `workspace_id`/`actor_*`/`scope_context`；`synthesize_node` 按 `user_role` 分流提示词并对 `operator` 过滤 SQL/表名/字段名）
  - `apps/agent/tests/test_admin_datasources_audit.py`（**仅补了 import 和 `multi_tenant_scope` 断言，角色过滤与多库对话单测尚未写完**）
- **验证状态**：`apps/agent` 全部单测 **未验证**。

---

## 3. 晚上继续的收尾步骤（按顺序执行）
1. **补齐 `apps/agent` 收尾与 2 处细节核对**（派 `codex` / `[backend]` 执行，严禁内置子 Agent 写 `backend` 目录撞目录锁）：
   - 核查 `apps/agent/src/wms_agent/api/app.py` 的 `_chat_event_data`：目前对 `operator` 仍保留了 `"tool": data["tool"]`（英文工具名），确认是否一并脱敏或核对前端 `chat-reducer.ts` / `tool-call-card.tsx` 依赖，确保 `operator` 侧零 SQL/表名/英文工具名泄露。
   - 核查 `apps/agent/tests/test_admin_datasources_audit.py`：补完未写完的 `users.data_scope` 读写、`diagnose_agent_node` 强制注入 `scope_context`、以及 `operator` vs `developer` SSE 脱敏单测（注意保护 632-651 行旧 `tenant_id` 精确断言）。
   - 跑通 `apps/agent` 相关单测与前端 `npm run lint` + `npx tsc --noEmit`。
2. **Wave 2 轻量只读二次审核**（2 路 `flash` 只读子 Agent 并行查 `git diff`）：
   - 一路盯跨栈契约、多服务商隔离安全性与敏感列防漏码；
   - 一路盯前端去 AI 味规范与 `operator` 零 SQL 泄露。
3. **自动重启本地服务并探活**：
   - 执行 `node dev-control/manager.cjs restart mcp agent web`，确认 `:8101` / `:8100` / `:3001` 健康。
   - *注：若换到家里电脑，重启 `agent` 会自动执行 `006_user_data_scope.sql` 迁移，并请确认家里电脑 `.env` 与 `/admin` 数据源里的 `scope_rules` 已对齐 `supplierId`/`warehouseId`/`companyId`。*
4. **交付用户人工亲测**：
   - 在 `/admin` 给 `ops_alice` 配置指定多服务商/仓库视角、给 `ops_bob` 配置卖家视角；
   - 用同一真实业务问题分别以 `ops_alice`（只看业务进度与中文解读，不见 SQL/表名）和 `dev_li`/`admin`（可见数据源、SQL、耗时、护栏结果）对比实测 `/chat`。
5. **（可选）调度防呆小修**：
   - 下午复盘发现总控误派内置子 Agent 改 `[backend]` 目录时，在读完 7 分钟代码首次写文件才被 `PreToolUse` 目录锁拦截；后续有空可让 `codex` 优化 `.agent-hub/bin/agy_hook.py` 做前置拦截。