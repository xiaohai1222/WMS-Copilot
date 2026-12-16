# WMS-Copilot 跨机交接文档（2026-12-16 晚 · 家里收官，明日公司集中亲测）

## 一、当前分支与最新基线
- **当前分支**：`feat/rca-engine-refactor`
- **今晚完成总览**：底层核心框架与根基已全部调整完毕（公司实测 7 项修复 + 前端 Vue 2 / JS 代码图谱与前后端 HTTP 跨仓桥接），已通过单测、前端静态门禁、Codex 终审与家里本机 7 仓全量建图实测，代码已推送到远端。

---

## 二、今晚完成的两轮核心改动清单

### 第 1 轮：公司实测 7 项问题（P0/P1/P2）闭环修复 + 规则加固
1. **跨端/跨模块共同契约铁律**（`AGENTS.md`）：发车前全仓检索上下游消费点、锁定中间接线文件独占归属、优先使用编译期穷举校验。
2. **P0-1｜研发交接卡显示与刷新还原**（`apps/web/lib/sse/parse.ts`）：补齐 `"dev_handoff"` 事件，升级为 `Record<SseEventName, true>` 编译期穷举 + `Object.prototype.hasOwnProperty.call` 安全守卫。
3. **P0-2｜技术流程问题不再被老规则路由截胡**（`apps/agent/src/wms_agent/graph/guards.py`、`nodes.py`）：新增业务流程问法识别守卫，技术角色问系统流程/调用链且工作区已挂载代码仓时，免单号/免租户直接进入代码图谱排查链路。
4. **P0-3｜读码工具重排与防连续空搜死循环**（`apps/agent/src/wms_agent/mcp_client.py`、`nodes.py`）：`CODE_CHAT_TOOL_SCHEMAS` 按「表血缘 → 调用图 → 符号定位 → 读切片 → 跨仓追踪 → 兜底搜索」重排；连续 2 次中文空搜强制硬切换拦截。
5. **P1-1｜屏蔽演示库、防撞 `SELECT *` 与客服防甩锅/隐藏英文报错码**（`nodes.py`、`prompts.py`、`apps/web/components/chat/tool-call-card.tsx`）：非演示查询彻底过滤 `demo` 数据源；将 `G2_SELECT_STAR` 纳入单次自愈；查库全失败时严禁归因用户单号录错；前端折叠连续查库工具卡，客服视角隐藏底层英文护栏代号。
6. **P1-2 / P2-1 / P2-2｜运营进度文案、右侧抽屉焦点与管理台文案收口**（`activity-capsule.tsx`、`inspector-panel.tsx`、`workspaces-panel.tsx`）：运营部分失败文案改为“（部分查询未完成）”；右侧无引用默认停在「业务速览」且锁定用户手动切换；清理管理台过时 Phase 2.3 占位文案。

### 第 2 轮：前端 Vue 2 / JS 代码图谱与前后端 HTTP 跨仓桥接
1. **Vue 2 模板解析器**（新建 `apps/mcp-server/src/wms_mcp/tools/code_graph/vue_template_parser.py`）：标签栈匹配最外层 `<template>`（不被嵌套 `slot-scope` 截断），基于 `html.parser` 提取按钮中文文案、`@click`/`@change` 等事件及精确行号。
2. **Vue/JS 语法树解析器**（新建 `apps/mcp-server/src/wms_mcp/tools/code_graph/vue_js_parser.py`）：基于 `tree-sitter-javascript` 解析 Vue `<script>` 与 `.js`（含 158 个 API 接口封装与嵌套路由），统一 `vue:`/`js:`/`route:` 命名空间防冲突，静态 URL 产出 `http_call` 边，动态 URL 绝不强连。
3. **前后端 HTTP 双向精确桥接**（新建 `apps/mcp-server/src/wms_mcp/tools/code_graph/http_bridge.py`）：合并 Java 类级与方法级 `@RequestMapping` 路径并校验 HTTP 请求方式（GET/POST 等），实现前端接口与后端 Java Controller 的双向跨仓精确桥接（严禁跨工作区越权、严禁同路径异方法误连）。
4. **图谱存储与查询接线**（`apps/mcp-server/src/wms_mcp/tools/code_graph/store.py`、`pyproject.toml`、`tests/test_code_graph.py`）：接入 `.vue`/`.js` 扫描构建（保留 `app.js`）、按语言独立统计解析率并设 70% 回滚门禁、支持按中文按钮文案查符号、升级跨仓连续 BFS。

### 已验证项与未验证项
- **已验证**：后端 Agent 核心单测 58/58 passed；MCP 代码图谱单测 13/13 passed；前端 `tsc` + `eslint` 0 报错；家里本机 7 个仓库（6 Java + 1 Vue 前端，其中 Vue 648/648 = 100% 解析，30,080 符号 / 60,651 边）建图与 3 组跨仓正反向查询全部实测通过；Codex 终审均已闭环。
- **未验证（留待明日公司实测）**：浏览器三角色端到端实测；`evals/e2e_role_acceptance.py`（需配置 `E2E_PASSWORD` 环境变量）；公司电脑本地 7 个仓库的图谱重建（`data/code_graphs/` 被 `.gitignore` 忽略，需在公司本机重建一次）。

---

## 三、明天到公司无缝衔接清单（3 步生效）

1. **拉取最新代码并补装 MCP 新依赖**：
   ```powershell
   git pull --ff-only
   apps\mcp-server\.venv\Scripts\python.exe -m pip install "tree-sitter-javascript>=0.23.0"
   ```
2. **重启托管服务并清理旧演示库（若公司库里还有 `wms-demo-pg`）**：
   ```powershell
   node dev-control/manager.cjs restart mcp
   node dev-control/manager.cjs restart agent
   node dev-control/manager.cjs restart web
   ```
   - 如管理台数据源中仍残留 `wms-demo-pg`，在管理台手动点删除即可（代码层也已兜底屏蔽）。
3. **在公司电脑一键重建全仓 7 个代码图谱**（总耗时约 1 分钟，建完立即全仓 + 跨仓生效）：
   - 让 AI 在公司会话直接对工作区全部活跃仓库（Vue 前端 + 6 个 Java 后台仓）调用 `build_repo_code_graph` 完成本机建图落盘。

---

## 四、明日公司 5 步集中亲测引导

1. **研发视角｜前端复杂页面 + 前后端跨仓追踪**：问“待审单页点审核订单按钮后，前端怎么调接口、后端怎么改订单状态的？”→ 验证直出前端按钮/方法 → API 封装 → Java Controller 全链路与研发交接卡（F5 刷新仍还原）。
2. **研发视角｜整体业务流程**：问“订单创建到估算费用的整体业务流程是怎么走的？”→ 验证不再被规则路由截胡，直接走代码图谱。
3. **客服视角｜真实单号排查**：查真实订单号 → 验证连续查库自动折叠、无 `G2_SELECT_STAR` 等英文内部码、查库失败不甩锅单号录错。
4. **运营视角｜脱敏与抽屉焦点**：核验顶部进度无“含失败记录”歧义，右侧无规则引用时默认停在「业务速览」且手动切换不被覆盖。
5. **管理台与自动化回归（可选）**：核验工作区卡片无过时占位文案；若配好 `E2E_PASSWORD` 可顺手跑一轮 `evals/e2e_role_acceptance.py`。

### 明天到公司新会话开工第 1 句话
> “我到公司了，请按 `.agent-hub/HANDOFF.md` 先帮我拉最新代码、给 MCP 补装 `tree-sitter-javascript`、重启 `mcp/agent/web` 并把公司本机挂载的全部代码仓库一键重建图谱，然后我开始按 5 步清单集中亲测。”
