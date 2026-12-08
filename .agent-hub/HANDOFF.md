# WMS-Copilot 跨电脑交接文档（2026-12-08）

## 一、当前所处阶段
- **已完成并验收**：Phase 2.3 **Wave 2.3-A**（Safe Multi-DB MCP + 8 道护栏 + `/admin` 数据源与 SQL 审计）
- **下一步待推进**：Phase 2.3 **Wave 2.3-B**（Project-Agnostic Code Explorer MCP + 脱敏双仓示例 + diagnose 联动）

## 二、今日已完成清单
1. **5 库本地只读 MySQL 接入与实测**：`wms_order`、`wms_order_history`、`wms_stock`、`wms_logistics`、`wms_config` 均通过 `.env` 引用（`env:WMS_MYSQL_*_DSN`）连通，只读体检全部正常。
2. **三维度作用域护栏与前端体验**：
   - 支持服务商（`supplierId`）、仓库（`warehouseId` / `stockWarehouseId` / `warehouse_id` / `warehouseid`）、卖家（`companyId`）三维度别名配置与表结构自感知校验。
   - 新增/编辑数据源弹框支持保存前「测试连接」，弹框与试跑抽屉支持 `Esc` 关闭，输入框/下拉框边框已加深。
3. **Agent Hub 看板升级**：进度卡片展示中文标题与预计耗时、`summary` 改用区间合并真实耗时、底部新增「交接文档」可编辑文本框。

## 三、明天公司笔记本 3 步开干
1. 执行 `git pull origin main` 拉取最新代码（如首次在该机运行，确认 `apps/mcp-server` 已安装 `sqlglot`、`pymysql`）。
2. 如需在公司机连本地只读 MySQL，在仓库根目录 `.env` 中配置 `WMS_MYSQL_*_DSN` 环境变量即可（凭据不入库）。
3. 启动本地服务，在对话中直接说「继续推进 Wave 2.3-B」即可无缝开干。