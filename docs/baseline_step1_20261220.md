# 第 ① 步改前同题基线（2026-12-20）

> 说明：以下均基于本地只读 MySQL 数据源实测，已全量脱敏，仅用于第 ① 步改造前后量化对照。

## 1. 改前实测基线

| 测试项 | 数据源 | 改前结果 | 耗时 | 暴露问题 |
| --- | --- | --- | --- | --- |
| `inspect_datasource_schema("tb_task_order%")` | `wms-order` | `table_count=1`, `tables=["tb_task_order"]` | 167.7ms | 命中空母表时丢弃全部分表组 |
| `export_datasource_catalog` (`tb_warehouse`) | `wms-config` | `exported_cols=40`, `has_timeZone=False`, `has_comment=False` | 88.4ms | 40 列硬截断丢失第 46 列 `timeZone`，且缺字段中文注释 |
| 缺表 `tb_jt_api_log12` 查询 | `wms-log` | `blocked` / `G3_EXPLAIN_FAILED`（无法生成或读取执行计划） | 90.2ms | 缺表无明确分表提示 |
| 空母表 `tb_task_order` 查询 | `wms-order` | `allowed` / `returned_rows=0` | 21.1ms | 放行空模板母表，易误判为无业务数据 |
| 凭证表达式 `SUBSTRING(appSecret, 1, 2)` | `wms-config` | `allowed` / `masked_columns=["s"]` / `returned_rows=1` | 21.0ms | 未在 SQL 授权层全 AST 禁引高敏凭证列 |
| 7 次混合查询（1/3/5/7 有效 + 2/4/6 语法拦截） | `wms-config` | 7 次均未触发 `G6_TURN_BUDGET_EXCEEDED` | — | 有效与失败未分级计数，无总尝试/总耗时上限 |

## 2. 改后实测对照（2026-12-20）

| 测试项 | 数据源 | 改后结果 | 耗时 | 改善结论 |
| --- | --- | --- | --- | --- |
| `inspect_datasource_schema("tb_task_order%")` | `wms-order` | `table_count=5`, 采样 `tb_task_order0` 等 5 张非空表，返回 380 列 | 151.9ms | 不再因命中空母表丢弃全部分表组 |
| `export_datasource_catalog` (`tb_warehouse`) | `wms-config` | `exported_cols=44`, `has_timeZone=True`（`仓库时区`）, `has_comment=True`, 凭证列 `0` 暴露 | 89.1ms | 取消 40 列截断保住 `timeZone`，敏感凭证列全过滤 |
| 缺表 `tb_jt_api_log12` 查询 | `wms-log` | `blocked` / `G4_SHARD_TABLE_NOT_FOUND`（提示仅有 `0~11` 缺失 `12`） | 965.9ms | 缺表直接明确提示，不再泛化报错 |
| 空母表 `tb_task_order` 查询 | `wms-order` | `blocked` / `G4_TEMPLATE_TABLE_FORBIDDEN`（提示改查 `tb_task_order0`） | 179.5ms | 禁止查空模板母表，防误判为无业务数据 |
| 凭证表达式 `SUBSTRING(appSecret, 1, 2)` | `wms-config` | `blocked` / `G2_SENSITIVE_COLUMN_FORBIDDEN` | 11.4ms | SQL 授权层全 AST 拦截高敏凭证列 |
| 9 次连续有效查询 | `wms-config` | 前 8 次 `ok=True`，第 9 次触发 `G6_TURN_BUDGET_EXCEEDED` | — | 有效查询 8 次 / 失败 6 次 / 总尝试 12 次 / 耗时 15s 分级管控生效 |
| 5 个本地数据源目录重同步 | PG 目录 | 全部 `ok=True`, `embedding_degraded=False`，`wms-log` 4 张月份表均写入精准分表提示 | 39s | 目录与向量索引已刷新生效 |
