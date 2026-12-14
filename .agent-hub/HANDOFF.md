# WMS-Copilot 跨机交接文档（2026-12-14）

## 一、当前分支与最新基线
- **当前分支**：`feat/rca-engine-refactor`（多余远端分支 `feat/rca-engine-refactor-1214` 已删除）
- **今晚代码状态**：**未修改任何业务代码**；已完成远端融合、冗余脚本/旧评测日志清理、12 月收官排期落盘（`docs/04_V2_AI执行大纲与阶段任务清单.md`），并升级 `AGENTS.md` 写入全流程 Codex 双审与验收准则。
- **今晚 A0 5 样本 + 11 图实测核心根因**：
  1. 本地 14 个数据源 `sharding_rules` 仅含 `scope_rules`、**缺少 `table_semantics`**，导致 `order_playbook.py` A2 确定性直查剧本 100% 未触发，三角色退回盲调 schema 并撞 `G6_TURN_BUDGET_EXCEEDED`（6 次上限）。
  2. `apps/web/components/chat/tool-call-card.tsx` 对连续同类工具调用无折叠、无子目标摘要，刷屏感严重。
  3. `apps/agent/src/wms_agent/graph/prompts.py` 客服视图在无记录时仍在正文平铺底层表名「转研发排查单」，且出现把 `tb_ordertask_log0~34` 误判为“按小时分表”的幻觉。
  4. 源码链路纯 grep 扫盘慢（70~110s）且漏抓核心算费主入口 `AmountTask.java:654`、`StockwarehouseServiceImpl.java:1828`。

---

## 二、公司 vs 家里双机协同方案
> 差异约束：公司电脑数据库较少且**无 `wms-log` 库**，但 **Java 代码仓完整**；家里电脑 14 个数据源完整（含 `wms-order` / `wms-order-history` / `wms-log`）。

### 1. 明早公司白班（主攻任务 A + B，严禁阻塞 A2 发版）
- **任务 A（P1 交互与边界，不依赖 `wms-log`）**：
  1. `apps/web/components/chat/tool-call-card.tsx`：连续同类 `inspect_datasource_schema` / 代码检索做前端折叠与可读摘要降噪。
  2. `apps/agent/src/wms_agent/graph/prompts.py`：客服视图收口——严禁臆断分表规则；查询无记录/疑似单号有误时禁止平铺底层表名「转研发排查单」。
  3. 排查 A0 中 `dev_li` 出现 `history_tool_count=0` 的根因（先定位是代码/路由还是环境原因）。
- **任务 B（A2 缺 `order_log` 降级加固）**：
  - 核对 `apps/agent/src/wms_agent/graph/order_playbook.py` 在仅配 `order_main`（无 `order_log`）时的行为，严格区分「未配置 / 无权限 / 连接失败 / 查询无记录」，禁止降级绕权，确保公司少库环境也能稳定走通主表直查。
- **任务 C（若余力充足，单开独立分支 `feat/b1-code-graph` 启动 B1）**：
  - 利用公司完整 Java 仓开发 `tree-sitter-java` 静态调用图索引（硬验收：召回 `AmountTask.java:654` + `StockwarehouseServiceImpl.java:1828`、冷暖查询 P95、索引更新），严禁混入 `feat/rca-engine-refactor` 阻塞 A2 发版。

### 2. 明晚回家（全库含 `wms-log` 联调收口）
- 核实 `wms-order` / `wms-order-history` / `wms-log` 真实分表路由与索引（严禁盲加 `OR` 防全表扫描撞 `G3`）→ 保留 `scope_rules` 写入 `table_semantics` → 三角色全库回放 + A0 对比（暂缓提高 G6 配额，先消重复调用）→ 经 Codex 验收后合入 `main` 并打 `v2.0-rc1-a2`。

---

## 三、新会话开工第 1 步
1. 执行 `git pull` 拉取最新 `feat/rca-engine-refactor`。
2. 主控只读 `AGENTS.md`（已含**全流程 Codex 方案审核 + 交付验收准则**）与 `docs/04_V2_AI执行大纲与阶段任务清单.md`。
3. 直接从公司「任务 A + 任务 B」出具体修改方案，先过 Codex 红队审核再动手。
