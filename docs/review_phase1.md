# Phase 1 MCP Server 生产就绪审查

审查日期：2026-12-03  
范围：`apps/mcp-server/src/wms_mcp` 的 7 个工具、资源、健康探针和数据库层，交叉核对初始化 DDL、种子数据、架构与现有集成测试。以静态链路和约束核对确认风险，以本机模拟库的只读测试验证正常路径。

## 上线结论

**暂缓生产开放。** 有两个 P1 上线阻断项：工具层缺少可信授权及租户边界，工单写入的去重检查也无法保证并发下的唯一性。另有 7 项 P2 影响业务正确性、可用性或运维判断。

| 级别 | 数量 | 处理时机 |
| --- | ---: | --- |
| P1 | 2 | 接入任何真实业务数据或生产调用方之前 |
| P2 | 7 | 对应工具进入生产调用链之前 |

## P1 审查发现

### 1. 工具入口缺少可信授权，工单直接记录为已审批

- **证据**：[server.py:40](../apps/mcp-server/src/wms_mcp/server.py#L40) 注册服务时未配置认证，也未在工具入口取得经过验证的主体和租户范围。[tickets.py:73](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L73) 接受调用方给出的 `approved_by` 和可选会话 ID，[tickets.py:185](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L185) 直接写入 `APPROVED`。订单详情会返回租户余额和授信，账单和轨迹也可按业务编号直接查询。工单列表的空过滤会查询全局最近记录。库存的租户过滤只约束快照，SKU 解析和返回的映射仍跨租户。[orders.py:30](../apps/mcp-server/src/wms_mcp/tools/orders.py#L30) · [billing.py:28](../apps/mcp-server/src/wms_mcp/tools/billing.py#L28) · [logistics.py:34](../apps/mcp-server/src/wms_mcp/tools/logistics.py#L34) · [tickets.py:22](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L22) · [inventory.py:30](../apps/mcp-server/src/wms_mcp/tools/inventory.py#L30)
- **影响**：默认回环监听缩小了访问范围。一旦可信进程边界扩大，例如接入网关或共享运行环境，服务本身无法判定调用方是否有权查看租户余额、账单或审批工单。Agent 层 HITL 只能保护经过该编排入口的路径。
- **修复与验收**：在 MCP 或其不可绕过的服务边界认证主体，并由认证上下文提供租户范围。查询、映射和重复工单检查均使用该范围。工单写入验证绑定租户、动作和参数的可信审批记录，以认证身份记录审批人。按无权限、跨租户、无审批及有效授权四类断言核对访问结果。[架构设计 §3](architecture.md#3-langgraph-状态机流转设计phase-3-实现蓝图)

### 2. 工单防重存在并发竞态，且缺少无订单工单的幂等键

- **证据**：[tickets.py:146](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L146) 先查活跃工单，[tickets.py:199](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L199) 再插入，每次数据库调用独立借连接。DDL 只在工单号上建主键，不能约束业务重复。无订单号时整个防重分支不执行。[db.py:59](../apps/mcp-server/src/wms_mcp/db.py#L59) · [01_schema.sql:130](../infra/init_sql/01_schema.sql#L130)
- **影响**：两个请求可分别读到没有活跃工单，然后都提交，导致重复调账或赔付流转。响应丢失后的重试也欠缺稳定的请求标识。
- **修复与验收**：为有订单的活跃工单增加数据库级业务唯一约束，原子处理冲突。给无订单的快照修复定义租户、仓库、SKU 和快照范围对应的业务键，并用稳定审批操作 ID 支持重试。通过隔离环境验证同一操作的并发提交只产生一次有效写入，关闭后是否允许新办按业务状态机验证。现有测试覆盖顺序重复，未覆盖并发。[test_mcp_client.py:201](../apps/mcp-server/tests/test_mcp_client.py#L201)

## P2 审查发现

### 3. 工单存在性、归属与类型缺少交叉校验

[tickets.py:113](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L113) 仅在调用方省略租户时回查订单。提供租户时只确认租户存在。工单对租户与订单缺少数据库外键或等价约束，[schemas.py:23](../apps/mcp-server/src/wms_mcp/schemas.py#L23) 的可空关联订单也未按类型限制。结果可能是孤立工单、归错租户，或在缺少订单时创建赔付工单。建议所有订单型工单都解析权威订单归属并校验租户，非订单型按类型验证仓库、SKU 和快照范围，持久化层同时约束合法状态与金额。验收覆盖归档单、未知订单、错误租户、待定租户状态和无订单赔付。[01_schema.sql:130](../infra/init_sql/01_schema.sql#L130)

### 4. 轨迹补拉返回排队成功，但没有任务投递

[logistics.py:118](../apps/mcp-server/src/wms_mcp/tools/logistics.py#L118) 只查询轨迹并阻止已妥投件，[logistics.py:146](../apps/mcp-server/src/wms_mcp/tools/logistics.py#L146) 随即生成随机 ID，返回 `QUEUED` 和 30 秒预计回调。当前链路没有持久化任务、任务投递或承运商请求。现有测试只断言响应字段。运营可能据此等待实际不会到来的更新。接入真实队列前应返回明确的模拟或未接入状态。接入后以任务持久化确认排队，约束同运单的并发补拉、冷却时间和失败重试，并验收可按返回 ID 查询状态。[test_mcp_client.py](../apps/mcp-server/tests/test_mcp_client.py)

### 5. 连接池启动与关闭脱离服务生命周期，慢查询会占住资源

[db.py:43](../apps/mcp-server/src/wms_mcp/db.py#L43) 在工作线程中无锁地惰性初始化全局池，首次并发请求可能各自构造池。服务启动路径未注册关闭回调，测试夹具单独调用 `db.close()`。借还连接和游标用上下文管理覆盖，常规路径没有发现显式漏还连接。数据库执行通过同步线程转接，应用未显式配置 SQL 执行、锁等待或健康检查预算。请求取消也没有显式把取消传到 SQL。建议每进程由生命周期初始化一个池并在退出时关闭，设置分层超时和背压，验证首次并发、池耗尽、慢 SQL、取消和优雅退出。[db.py:59](../apps/mcp-server/src/wms_mcp/db.py#L59) · [db.py:90](../apps/mcp-server/src/wms_mcp/db.py#L90) · [server.py:294](../apps/mcp-server/src/wms_mcp/server.py#L294) · [conftest.py](../apps/mcp-server/tests/conftest.py)

### 6. 查询接受互相冲突的标识，分页后推断工单状态

[logistics.py:34](../apps/mcp-server/src/wms_mcp/tools/logistics.py#L34) 对同时传入的订单号与运单号用 OR 匹配，按更新时间选一条，可能返回另一个订单的轨迹。[orders.py:59](../apps/mcp-server/src/wms_mcp/tools/orders.py#L59) 将内部号和外部号放在同一无排序查询里，外部单号缺少租户、平台维度的唯一性保证。[tickets.py:49](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L49) 在 LIMIT 之后计算 `has_open_ticket` 与 `total_count`，旧的活跃工单被新记录挤出当前页后会被漏报。建议同时提供的标识必须指向同一记录，拆分内外部单号解析并返回歧义状态，以独立 EXISTS 查询活跃状态，明确当前页数量。验收覆盖冲突标识、多候选和活跃工单跨页。

### 7. 快照摘要把未标记截断当成库存一致，结果规模缺少上界

[inventory.py:83](../apps/mcp-server/src/wms_mcp/tools/inventory.py#L83) 计算了库存和体积差，[inventory.py:122](../apps/mcp-server/src/wms_mcp/tools/inventory.py#L122) 却可在差额非零且未标记截断时输出“一致”。`found=true` 也包含只有 SKU 映射、没有快照的情况。库存映射与 [billing.py:39](../apps/mcp-server/src/wms_mcp/tools/billing.py#L39) 的费用明细均无行数上限，随历史增长会增大内存和模型上下文开销。建议将映射命中、有无快照、差异及原因分别建模，长结果分页，并验证未标记截断的差异、零条与大结果集。

### 8. 后端故障缺少稳定错误语义，写入回执依赖隐式成功

[server.py:55](../apps/mcp-server/src/wms_mcp/server.py#L55) 直接等待数据库探测，连接失败可进入框架异常路径，无法稳定返回设计中的 503 JSON。业务数据库层也把驱动异常原样交给调用链，工具校验还会回显完整异常文本。查无记录的分支本身有 `found=false`，静态未发现把 DB 异常直接转换为空结果。与此同时，[db.py:87](../apps/mcp-server/src/wms_mcp/db.py#L87) 先提交再序列化，[tickets.py:214](../apps/mcp-server/src/wms_mcp/tools/tickets.py#L214) 对空 `RETURNING` 结果仍返回成功。建议为不可用、超时、冲突等建立稳定错误映射，服务端日志保留诊断上下文，对调用方返回脱敏信息。校验写入回执，使用操作 ID 处理提交成功后响应失败。验收覆盖 DB 中断、池饱和和空回执。

### 9. 金额、输入长度与数据库运行权限需要生产约束

[schemas.py:31](../apps/mcp-server/src/wms_mcp/schemas.py#L31) 用浮点数接收金额，下游四舍五入后才入库。[db.py:18](../apps/mcp-server/src/wms_mcp/db.py#L18) 也提前把数据库 Decimal 转成 float，复用到财务聚合。多个只读标识和补拉原因缺少长度约束，配置金额上限缺少有限性和数据库量程约束。建议在入口使用有限、两位小数的 Decimal，按 DDL 限定标识长度，明确空白过滤和分页语义。生产配置同时应使用强制注入的最小权限数据库角色。仓库开发默认 DSN 与 Compose 初始化用户同名，未定义生产角色分权。验收覆盖分位边界、非有限配置、超长输入及角色权限。[config.py:27](../apps/mcp-server/src/wms_mcp/config.py#L27) · [config.py:44](../apps/mcp-server/src/wms_mcp/config.py#L44) · [docker-compose.yml:9](../infra/docker-compose.yml#L9)

## SQL 注入与验证口径

业务数据通过 psycopg 占位符绑定。工单列表与库存快照的动态 SQL 只插入固定条件片段，当前审阅范围未发现用户输入直拼 SQL。参数绑定和租户授权是两个独立的验收项。

在本机 5435 的模拟库以 `default_transaction_read_only=on` 运行官方 MCP 客户端集成测试，**8 项通过，2 项主动跳过**。覆盖健康探针、工具与资源发现、六种种子场景。跳过建单及轨迹补拉用例。测试启动时出现一条 pytest 插件已加载的断言重写警告。连接释放在异常和取消下的表现、竞态及故障恢复仍需在隔离环境按上述验收项实测。
