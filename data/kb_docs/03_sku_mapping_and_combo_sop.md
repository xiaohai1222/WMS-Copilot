# 《多平台店铺 SKU 映射留存、组合 SKU 拆分与待审核卡单排查 SOP》

> 文档编号：KB-SKU-003 ｜ 业务分类：SKU_SOP ｜ 生效版本：v2026.1（脱敏模拟规则）

## 1. 订单入库校验与待审核（PENDING_AUDIT）拦截机制

### 1.1 多渠道推单入口
跨境云仓订单支持五大接入渠道（`source_channel`）：自有 OMS 推单（`OMS_PUSH`）、外部 ERP 定时拉单（`ERP_SYNC`）、客户开放 API 推单（`OPEN_API`）、TMS 后台手动录单（`TMS_MANUAL`）与系统补发单（`SYSTEM_SELF`）。

### 1.2 待审核阶段五大前置校验项
所有新进入热表 `orders` 的订单默认处于 `PENDING_AUDIT`（待审核），必须全部通过以下 5 项校验才可流转至 `PENDING_DISPATCH`（待交运）：
1. **租户状态校验**：`tenants.status` 必须为 `ACTIVE`，若为 `FROZEN` 则直接拦截。
2. **账户可用额度校验**：`balance_cny + credit_limit_cny` 须覆盖订单预估运费与操作费。
3. **店铺 SKU 映射校验**：必须存在状态为 `MATCHED` 的 `shop_sku -> warehouse_sku` 映射关系。
4. **物流渠道与仓库匹配**：所选承运商支持目标发货仓（如 `SZ-A01`）与目的国流向。
5. **默认包材规格校验**：商品重量/体积成功匹配包材规格（`BOX-S` / `BOX-M` / `BAG-L`）。

## 2. 店铺 SKU 未映射留存与补配处理（SKU_UNMAPPED）

### 2.1 为什么“未映射留存”而不是直接拒单？
跨境卖家通常在 Amazon、Shopify、TikTok、eBay 同时上架同一款商品，但各平台前端店铺 SKU 命名完全不同（例如 `AMZ-EARBUD-BLK-01` 和 `SHP-TWS-BLACK` 实际都指向仓内同一实货 `SKU-WH-1001`）。
为避免新开店铺上新漏配映射导致批量丢单，系统采用**宽容留存策略**：
- 允许订单先落库并停留在 `PENDING_AUDIT` 状态，`warehouse_sku` 暂置为 `NULL`；
- 同时在 `sku_mappings` 表自动插入一条 `mapping_status = UNMAPPED` 的占位记录，并在订单写入 `audit_block_reason = SKU_UNMAPPED:...`。

### 2.2 SKU 未映射卡单标准排查与修复步骤
1. 调用 `get_order_detail` 确认订单卡在 `PENDING_AUDIT` 且阻断原因为 `SKU_UNMAPPED`，同时确认租户账户余额正常（排除欠费拦截干扰）。
2. 查看同租户名下其他平台已映射成功的参考列表（`tenant_matched_sku_references`），核对是否存在同款商品的既有仓内 SKU（例如 TikTok 新品 `TT-EARBUD-PRO-NEW` 与同租户 Amazon/Shopify 的耳机 SKU 核对是否共库或需新建仓内 SKU）。
3. **禁止系统盲目猜测自动绑定**：由于不同代际耳机（如标准版 vs Pro 版）物理包装与库存不同，Copilot 只能列出候选参考，必须发起 `SKU_MAPPING_FIX` 工单（金额为 `0.00` 元）交由运营/客户人工确认映射关系后，再重新触发审核放行。

## 3. 组合 / 虚拟 SKU（Combo SKU）拆分与扣减规则

### 3.1 组合 SKU 占库与拣货规则
- 当 `sku_mappings.is_combo = TRUE` 时（例如 `AMZ-CAMP-BUNDLE` 映射至组合 SKU `SKU-WH-2008`，其 `combo_components` 为 `SKU-WH-2001 × 1` 与 `SKU-WH-2002 × 2`），仓库在 `ALLOCATING`（配货）与 `PICKING`（分拣）环节按子件配比**原子化扣减各子件库存**。
- **缺货整单挂起原则**：只要任意一个子件可用库存不足，整笔组合订单必须挂起等待补货，禁止拆单部分发走导致海外买家收到残缺套装。
- **计费关联**：组合 SKU 若需仓库现场装盒塑封，订单会额外勾选 `need_mes_processing = TRUE` 并按 `ASSEMBLY` 或 `LABELING` 计收 MES 加工费。
