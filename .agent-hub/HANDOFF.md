# 跨电脑无缝交接快照（HANDOFF）

- **交接时间**：2026-12-23 17:01:19
- **来源机器**：WIN-KF3R785BE8T
- **上一任总控主体**：antigravity
- **Git 分支 / 最近提交**：`feat/rca-engine-refactor` / `7cd51cc chore(rules): 补充单路优先、分工表必填项与正则审阅降噪口径`

## 交接说明（下一台电脑的任意总控直接从这里接班）

## 一、今日已完成（2026-12-23 公司机收官）

- **当前分支**：`feat/rca-engine-refactor`（已推送至 `origin/feat/rca-engine-refactor`，治理基线已封箱 `governance_write_enabled=false`）。
- **业务收尾（`f99198d`）**：
  - `apps/agent/tests/test_graph_and_api.py`：`demo_workspace` 夹具改为显式 `AsyncMock`。
  - `apps/agent/src/wms_agent/graph/guards.py`：加固 JSON/中英文冒号/转义引号/未闭合引号保守脱敏（方案 A）/括号与 Base64 `=` 填充凭据边界；按来源区分列名白名单（保留 `服务商/租户 ID`，短表名仍强脱敏）；屏蔽正文底层英文 MCP 工具名（如 `query_call_graph` → `调用链分析`，代码围栏内保留）。
  - `apps/web/components/chat/dev-handoff-card.tsx`：修复代码定位列表重复 `key`。
  - `docs/04_V2_AI执行大纲与阶段任务清单.md` 与 `docs/interview_qa.md`：已更新 Step 2.3 收尾进度与双视角流式脱敏/防扫表早停面试复盘。
- **规则优化（`7cd51cc`）**：
  - `AGENTS.md` 与 `docs/agent_playbook.md`：补充单路优先、分工表必填体量与工具/模型、正则审阅降噪口径。
- **已实测证据**：
  - `test_role_views_and_tenant_guard.py` **67/67 passed**、`test_code_explorer.py` **38/38 passed**、前端 `tsc` + `lint` **0 errors**。
  - 公司机 `mcp`/`agent`/`web` 探活 **200**；非流式 403 越权、跨租户拦截、全表扫描硬拦截与跨轮防继承、纯系统机制放行、客服多轮补租户与正文脱敏、历史回放一致性全部通过。

## 二、未验证边界（留待回家全量库）

- 公司机 MySQL 缺少全量订单 `2012119D2PPTUE` 与 41GB `wms_log` 大日志库；本地 PG 亦未导入 V1 Demo 知识库切片（`test_rule_only_skips_mcp_tools` 缺 `citations`）。

## 三、回家后 4 步实操清单

1. **同步代码**：`git pull --ff-only`（今日零新增依赖、零新增 SQL 迁移、零新增 `.env` 变量，无需重装环境）。
2. **重启三端**：`node dev-control/manager.cjs restart mcp; node dev-control/manager.cjs restart agent; node dev-control/manager.cjs restart web`。
3. **全量库验收**：用 `dev_li` 实测服务商 `1008` 订单 `2012119D2PPTUE`（核验日志库命中、跨仓源码定位与研发定位浮框），并设置 `$env:E2E_PASSWORD` 后运行 `apps/agent/.venv/Scripts/python.exe evals/e2e_role_acceptance.py`。
4. **合入 `main` 与后续排期**：验收通过后合入 `main`（12/25 功能硬冻结）；12/26~12/28 全量跑 `eval_dataset.jsonl` + A0 对比、更新 `README.md`、录 3 分钟演示视频并打 `v2.0-final`；12/29~12/31 面试 STAR 话术与 `docs/interview_qa.md` 模拟追问。

## 交接时工作区状态参考

```text
(工作区干净)
```
