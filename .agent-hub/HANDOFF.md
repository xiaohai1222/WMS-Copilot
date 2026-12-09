# WMS-Copilot 跨电脑交接文档（2026-12-09）

## 一、当前所处阶段
- **已完成并验收**：
  - Phase 2.3 **Wave 2.3-A**（Safe Multi-DB MCP + 8 道护栏 + `/admin` 数据源与 SQL 审计 + 5 库只读 MySQL 连通）
  - **Agent Hub（`:8200`）调度与监控体验全套优化**（标题人话化、子任务去重、历史 P60 自动校准 ETA、Codex 模型展示、钩子防误拦、单测增量与分片提速）
- **下一步待推进**：
  1. 明天首轮派单时实测核验本次调度优化效果（1 卡去重、动宾标题、`预计 …（推进中）`、Codex 结算表模型名）。
  2. 直接进入 **Phase 2.3 Wave 2.3-B**：Project-Agnostic Code Explorer MCP + `data/demo_sandbox_repos/` 脱敏双仓示例 + `/admin` 仓库管理 + `diagnose` 联动。

## 二、今日已完成清单（`.agent-hub/`）
1. **看板任务卡片与残留过滤**（`hub.py`、`agy_hook.py`、`index.html`）：
   - 过滤主会话旧步骤/旧标题残留，终态隐藏无效预计字段。
   - 双源合一去重：同一子 Agent 的 `subagent` 与 `antigravity_live` 合并为 1 张卡片，彻底消除「1 任务 2 张卡」与「子任务执行中」。
   - 标题人话化：规范子 Agent 使用 6–14 字中文动宾标题，命中泛化角色黑名单时自动从任务首句提炼标题与摘要；前端副标题与主标题重复时自动隐藏。
2. **ETA 精准度与温和提示**（`hub.py`、`index.html`）：
   - `dispatch` 按同执行体近 15 次成功任务的 P60 耗时自动校准 `eta_seconds`（样本不足用默认值：`codex=180s`、`cursor=150s`、`antigravity_subagent=45s`）。
   - 超出预计时间但仍有日志心跳时显示温和的 `预计 …（推进中）`，仅停滞或心跳 ≥ 90s 才告警 `可能停滞`。
3. **模型展示、钩子修复与执行提速**（`hub.py`、`agy_hook.py`、`run_tests.py`）：
   - 解析 Codex 日志头部 `model:` 字段写入 `token_breakdown.model`，结算表与历史任务可展示真实模型名。
   - 修复 `PreToolUse` 钩子误拦 PowerShell here-string 派单命令。
   - `run_tests.py` 新增 `--changed` / `--fast` 增量选测，全量升级按 `TestCase` 类分片并发；明确 Worker 完工前仅跑局部单测（85 条局部单测 3.02s 通过，整轮派单真实耗时由 470s 降至 141s）。

## 三、明天开工 3 步走
1. 执行 `git pull origin main` 拉取最新代码，启动本地服务（确认 `:8200` 看板正常）。
2. 新会话直接让总控先出 **Phase 2.3 Wave 2.3-B（Code Explorer MCP）** 的并发拆单方案，确认后再发车。
3. 在 Wave 2.3-B 首轮并发派单时，顺便在 `:8200` 看板上核验今天改完的卡片标题、去重、`推进中` 提示与 Codex 模型展示效果。